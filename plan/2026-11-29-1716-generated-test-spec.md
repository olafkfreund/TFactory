---
status: approved
issue: 1716
spec: spec/2026-11-29-1716-generated-test-spec.md
coders:
  1: codex # Carry the checked-in suite reference through planning and generation.
  2: codex # Preserve same-revision execution and separate evidence from writeback.
  3: codex # Extend bounded regeneration without widening discard eligibility.
reviewers:
  - agy # Review the draft for runner boundaries, provenance and verdict handling.
  - agy # Review the final diff independently from the Codex implementer.
---

# Plan: keep generated tests faithful to the acceptance criteria

TFactory generated a JSON-pairs assertion under the same path as the suite named
by the approved P1 criterion. The subject returned the specified objects. Reuse
the named checked-in suite as pinned, read-only evidence. Separately, a dissenting
judge's grounded contradiction can request a bounded repair for a stable generated
failure. Fresh execution and an accept on the same criterion are required to
replace the reject. The existing unanimous discard path keeps its vote threshold.

## Steps

1. **Bind the named suite at planning.** In `apps/backend/agents/planner.py:172`
   and `:405`, recognize a pytest file explicitly required by approved acceptance
   criteria. Bind the criterion and repository-relative path to the existing unit
   plan. Round-trip the read-only reference through
   `apps/backend/test_plan/subtask.py:17` and keep legacy files loadable. Validate
   against the trusted criteria and pinned git checkout. Require a tracked, regular
   Python test file inside the checkout. Refuse absolute paths, traversal, escaping
   links, missing files and attempts to target the suite for generated output.
   At `apps/backend/agents/gen_functional.py:609` and `:1385`, reserve the path
   before generation and carry the subtask to evaluation even if the plan needs no
   test generation. Model-authored command text or path declarations alone cannot
   authorize execution. Keep separate coverage for other criteria.
   **Check:** `pytest -q tests/test_planner.py tests/test_planner_integration.py tests/test_gen_functional.py tests/test_gen_functional_integration.py`.
   Include legacy plans, a suite-only plan, the P1 `tests/test_wordfreq.py` criterion,
   unapproved references, shadow generation and unsafe or missing paths.

2. **Run and account for the named suite.** In
   `apps/backend/agents/evaluator.py:732`, `:1251` and `:3105`, route the unit
   subtask through the existing isolated pytest runner. Revalidate the approved
   tracked file and pinned revision at execution. Supply the fixed pytest
   invocation and validated filename, keep the repository-relative layout,
   conftest discovery and existing dependency and isolation controls. Never stage
   a generated copy over the tracked path. Publish run evidence and the criterion
   mapping. A failed, missing, empty, wrong-revision or unavailable suite is a
   blocking result. Check `apps/backend/agents/nix_env.py:814` for staging and
   `apps/backend/agents/triager.py:1478` and `:1540` for evidence and Git writeback.
   Keep read-only source evidence in reporting, outside generated test commits
   and regeneration. Preserve normal judgment and writeback of generated tests.
   **Check:** `pytest -q tests/test_evaluator.py tests/test_evaluator_integration.py tests/test_host_pytest_runner.py tests/test_triager.py tests/test_triager_integration.py`.
   Run a network-disabled replay of the pinned P1 checkout and assert the source
   suite passes despite a generated namesake. Repeat with an implementation that
   returns pairs and assert a blocking red result. Verify the tracked blob and
   working tree stay unchanged and no source suite is included in writeback.

3. **Request repair on grounded split evidence.** At
   `apps/backend/agents/regeneration.py:47` and `:93`, allow a judged generated
   reject with stable assertion failure to use the existing budget when a
   dissenting judged vote quotes a real, unambiguous criterion. Reject invented
   quotes and conflicting criteria. At `apps/backend/agents/evaluator.py:3604`,
   `:3820`, `:3868` and `:3943`, carry that audit evidence through the existing
   repair prompt and freshly judge the replacement independently. Require the
   normal stability and mutation gate, an actual accept and the same criterion
   for split-vote replacement. Keep the original on a flag, an error, missing
   evidence or a reject. Keep discard restricted to the previous two-pass
   unanimous evidence. Preserve the existing merge invariant and regeneration
   cap. A checked-in suite cannot enter either regeneration path.
   **Check:** `pytest -q tests/test_regeneration_select.py tests/test_evaluator_regeneration.py tests/test_triage_report.py tests/test_triager.py`.
   Include the split `--top 0` replay, wrong and conflicting quotes, no or weak
   replacement, and a broken implementation accepting a forbidden negative
   value. Keep the previous unanimous repair and discard cases passing.

4. **Verify release with #1722.** The manager runs the focused suites, broader
   CI checks and an independent diff review. Release using the usual TFactory
   promotion and GitOps image pin procedure. After both fixes are running, use
   the existing guarded Factory P1 runner on each authorized attempt. Require
   the normal service merge, successful hidden check on the exact merge SHA,
   five post-merge signals and the two usage-bearing receipts. Diagnose failed
   attempts before retrying under the existing guard.

## Tests

Run the step checks from the worktree with TFactory's backend test environment,
plus `ruff check apps/backend tests scripts`,
`python scripts/ratchet_lint.py --base origin/dev`, and `git diff --check`.
Compare broader test failures with the same environment on the base revision.
Record the exact verified revision and final P1 evidence on Factory #3939.
Keep the service merge and usage gates enabled throughout.

## Rollback

Revert the code through the normal TFactory release and pin process. Existing
generated plans continue to use their original path. For an in-flight plan
containing the new suite reference, keep its old verdict and evidence with the
original image or replan from the pinned source after rollback. Preserve work
item receipts and failure reports.

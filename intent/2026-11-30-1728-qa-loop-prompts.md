---
status: draft
issue: 1728
author: olafkfreund
---

# Intent: TFactory's CLI QA loop either works or is gone

## Problem

`apps/backend/qa_loop.py` runs a reviewer→fixer loop. It loads its prompts
through `get_qa_reviewer_prompt` and `get_qa_fixer_prompt`
(`apps/backend/prompts_pkg/prompts.py:322`, `:442`). Those call
`_load_prompt_file("qa_reviewer.md")` and `("qa_fixer.md")`, but neither file
exists on `dev`, and git history has no commit that ever added them. The loop
therefore raises `FileNotFoundError` before its first session.

Two callers reach the loop, both through the manual `run.py` CLI:

- `cli/build_commands.py:109`, after a build, unless `--skip-qa` is given;
- `cli/qa_commands.py`, for `--qa`.

The production verify path does not reach it. `agents/verify_dispatch.py`
launches `agents/verify_pipeline.py`, which does not import `qa_loop`. So the
failure hits anyone running the CLI by hand, not the k8s verify jobs.

This was found by reading the code. It has not been reproduced by running it.

## Proposed outcome

One of these is true, depending on the answer to the open question below:

- **A. Restore:** `run.py --spec <id> --qa` starts a QA reviewer session
  instead of crashing. The two prompts exist under `apps/backend/prompts/`
  and carry the reviewer contract (#1721), as `review_lane` does.
- **B. Remove:** the CLI QA path is gone. `run.py --qa` and the post-build
  QA step are deleted, along with `qa_loop.py`, the two prompt getters and
  their tests. Nothing loads a prompt that does not exist.

## Affected users and systems

- TFactory `apps/backend`: `qa_loop.py`, `cli/build_commands.py`,
  `cli/qa_commands.py`, `cli/main.py`, `prompts_pkg/prompts.py` and
  `prompts/`.
- Anyone using the `run.py` CLI. The k8s verify jobs and portal are
  unaffected.
- No deploys, hosts or clusters.

## Constraints

- PR to `dev`. Merge only after the checks pass, with `--match-head-commit`.
- Keep the CI import-guard (#227) that protects `import qa_loop`. If B is
  chosen, update the guard rather than leaving it pointing at a deleted module.
- A: the prompts must not invent a QA sign-off schema. `update_qa_status`
  (`agents/tools_pkg/tools/qa.py`) stays the only writer.
- A: AIFactory's `qa_reviewer.md` and `qa_fixer.md` are a starting point,
  not a copy. They describe AIFactory's build QA, not TFactory's test-plan
  flow.

## Open questions

1. **Restore (A) or remove (B)?** I recommend **B**.
   - The verify pipeline replaced this path, and its only callers are
     hand-run CLI commands.
   - The prompts never existed in this repo, so nothing has worked here to
     regress.
   - The same cleanup was filed for PFactory as PF#1160.
   - Choose A if you still run `run.py --qa` by hand.

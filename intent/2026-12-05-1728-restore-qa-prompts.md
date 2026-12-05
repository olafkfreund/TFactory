---
status: approved
issue: 1728
author: olafkfreund
---

# Intent: the CLI QA loop can load its prompts

## Problem

`apps/backend/qa_loop.py` runs a reviewer→fixer loop. It builds its prompts
with `get_qa_reviewer_prompt` and `get_qa_fixer_prompt`
(`apps/backend/prompts_pkg/prompts.py:322`, `:442`), which load
`prompts/qa_reviewer.md` and `prompts/qa_fixer.md`. Neither file exists on
`dev`, and git history has no commit that added them. `_load_prompt_file`
(`prompts.py:303`) therefore raises `FileNotFoundError` before the first QA
session starts.

Two callers reach the loop, both in the `run.py` CLI:
`cli/qa_commands.py` (`--qa`) and `cli/build_commands.py` (after a build,
unless `--skip-qa`). The web server also starts `run.py` builds and adds
`--skip-qa` only in quick mode
(`apps/web-server/server/services/agent_service.py:3283-3285`), so a
full-mode web build that completes its subtasks reaches the loop too. The
k8s verify path (`agents/verify_pipeline.py`) does not import `qa_loop`.

CI stays green because `tests/test_qa_loop.py` mocks the two session
functions, so the prompt getters are never called.

This was read from the source. Nobody has reproduced it by running the CLI.

## Proposed outcome

- `get_qa_reviewer_prompt` and `get_qa_fixer_prompt` return a prompt
  instead of raising, so `run.py --spec <id> --qa` reaches its first
  reviewer session.
- The reviewer prompt starts with the vendored reviewer contract
  (`prompts/reviewer_contract.md`, #1721), as the review lane's prompt does.
  The #1721 spec left this to "whoever restores those prompt files".
- The reviewer records its verdict with `update_qa_status`, the one writer
  of `test_plan.json["qa_signoff"]`, which `qa_loop.is_qa_approved` reads.
- A test calls both getters without the SDK, so a missing prompt file fails
  CI from now on.
- Making the loop runnable does not make it approve by accident: only a
  verdict the reviewer records in the current round counts. Today the loop
  crashes before it can read an old approval; once it runs, an old
  `approved` must not pass for a reviewer that recorded nothing.

## Affected users and systems

- TFactory `apps/backend`: `prompts/` (two new files) and
  `prompts_pkg/prompts.py`; `tests/test_qa_loop.py`.
- Anyone running `run.py --qa` or a build without `--skip-qa`, by hand or
  through a full-mode web build.
- No hosts, clusters or deploys. The k8s verify jobs and the portal are
  unaffected.

## Constraints

- Restore, do not remove: `qa_loop.py`, its CLI entry points and the #227
  import guard stay. The one change inside the loop is the current-round
  rule above; its public API and call sites do not change.
- The prompts must not invent a sign-off schema. `update_qa_status`
  (`agents/tools_pkg/tools/qa.py`) stays the only writer of `qa_signoff`.
- The prompts describe TFactory's flow (generated tests checked against
  `spec.md` and `test_plan.json`), not AIFactory's build QA.
- The fixer is not a reviewer: it gets no reviewer contract and never
  records `approved`.
- Smallest change: no `qa_reviewer_quick.md`; quick mode already falls
  through to the full prompt when that file is absent (`prompts.py:343-345`).
- PR to `dev`. No cluster, gitops or secret changes.

## Open questions

1. The issue asks to decide between restoring the prompts and removing the
   QA loop. An earlier draft (branch `fix/1728-qa-loop-prompts`, 2026-11-30,
   never approved) recommended removal. This wave's scope is **restore**: it
   adds files and deletes nothing, so removal stays possible later. If the
   owner prefers removal, close this PR and say so on the issue.

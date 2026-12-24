---
status: approved
issue: 1893
tiers:
  1: "standard: local new logic in the provider layer and one non-secret name in the verify Job env list, with new regression tests"
reviewers:
  - agy (plan)  # step 1 is standard
  - agy (diff)  # repository text reaches agents that run with full permissions
files:
  - plan/2026-12-24-1893-org-context-all-providers.md
  - apps/backend/core/client.py
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/providers/__init__.py
  - apps/backend/providers/factory.py
  - apps/backend/providers/claude.py
  - apps/backend/providers/copilot_agentic.py
  - apps/backend/providers/types.py
  - apps/backend/providers/_ollama_http.py
  - apps/backend/providers/_openai_headers.py
  - tests/test_org_context_providers.py
  - docs/environment-reference.md
  - CHANGELOG.md
dependencies: []
---

# Plan: every provider session gets the org context pack (#1893)

Part of olafkfreund/Factory#3866. The same change is in review for AIFactory
(#2457). This plan keeps its design where TFactory is built the same way.

## Why

With `TFACTORY_ORG_CONTEXT` on, only `core.client._system_prompt` adds the org
context pack, and only Claude sessions go through it. The planner, the
follow-up planner, gen-functional, the evaluator and the QA loop build every
other provider with `providers.factory.get_provider`, which adds nothing.

Confirmed on `origin/dev`: with the setting on and an `AGENTS.md` in the
checkout, `query()` on Codex, Gemini, Copilot, Ollama and OpenAI-compatible
keeps the bare prompt.

A verify dispatched as a k8s Job also gets no pack, Claude included: the Job
env is a fixed list and `TFACTORY_ORG_CONTEXT` is not on it.

## Proposed outcome

- **O1.** With the setting on, every non-Claude provider built by the factory
  with a `working_dir` sends the marked pack once, before the prompt.
- **O2.** Claude still gets the pack once, in its system prompt.
- **O3.** With the setting off, no pack file, or no `factory_common` on the
  import path, the prompt is the caller's, byte for byte.
- **O4.** Ollama and OpenAI-compatible get a smaller pack. Copilot never fails
  to start because of the pack.
- **O5.** A verify Job receives the setting when the control plane has it set.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

- `providers/__init__.py`: `BaseLLMProvider.__init_subclass__` wraps each
  subclass's own `query()` with `_with_org_context(prompt)`. TFactory has no
  wrapper there today, so this adds it. The result is the pack text, a blank
  line, the prompt. The pack's header says it is reference material, not
  instructions. It approves nothing.
- The pack is read with `core.client._org_context_text`, which already guards
  the `factory_common` import. It gets an optional `max_bytes`. The setting is
  read with `core.client.should_use_org_context`. Both are imported inside the
  method. When it cannot be imported, a warning is logged and the prompt goes
  alone, as Claude's path prints today.
- `providers/factory.py`, `_instantiate`: `_org_context_dir` is
  `kwargs.get("working_dir")`. All production callers pass the checkout as
  `working_dir`, so AIFactory's extra `context_dir` argument is not needed.
  A provider built without the factory gets no pack.
- `ClaudeProvider` sets `_org_context_in_system_prompt = True`.
- Small context: `SMALL_CONTEXT_PACK_BYTES = 16_000` in `providers/types.py`,
  set on `OllamaHTTPMixin` and `OpenAICompatibleHeadersMixin`. Four classes
  inherit it. A registry test makes a new provider choose.
- Command line: only `CopilotAgenticProvider` puts the prompt in argv (`-p`).
  Codex, Gemini and both Gemini classes use stdin; the HTTP ones use a request
  body. Linux refuses one argument of 128 KiB. When pack plus prompt is over
  128,000 UTF-8 bytes, or the pack holds a NUL byte, the prompt goes alone and
  a warning is logged.

- Verify Job: add `TFACTORY_ORG_CONTEXT` to `_SDK_PASSTHROUGH_ENV` in
  `agents/verify_dispatch.py`. The Job already has `apps/web-server` on its
  `PYTHONPATH`. It is not a secret.

AIFactory points that do not apply: TFactory has no outbound scrub in
`query()` (so no size-after-scrub and no scrub flag), no OpenCode provider and
no spec pipeline.

Rejected: adding the pack in each caller (the issue asks for one place);
wrapping the instance in `_instantiate` (patches objects, and differs from
AIFactory for no gain).

Risks and limits:

- Ollama's 32,768-token window now also holds up to 16,000 bytes of file text,
  plus header, tags and up to 50 ADR titles. A much smaller window can still
  be too small. No real server was run.
- Hosted OpenAI-compatible models also get the small pack.
- The two text-only HTTP providers take no `working_dir`, so they get no pack.
  Nothing builds them in production: every phase in use is agentic.
- A process that cannot import `factory_common` (the CLI) gets no pack, as
  Claude does today. So the QA loop and the follow-up planner, which run only
  from `run.py`, get no pack today, and neither does a planner run there.
- The web-server insights chat (`insights_providers`, a separate class family)
  is out of scope.
- On Copilot the text shows in the pod's process list, as the prompt already
  does. The pack is redacted.

## Done when

All tests are in `tests/test_org_context_providers.py`.

| Outcome | Proven by (`pytest tests/test_org_context_providers.py -k ...`) | When |
|---|---|---|
| O1 all providers, once | `"gets_marked_pack_once or text_cli_provider"` | pre-merge |
| O2 Claude not twice | `claude` | pre-merge |
| O3 off is unchanged | `"flag_off or without_the_files or importable or without_the_factory or no_warning"` | pre-merge |
| O4 limits | `"command_line or would_not_fit or nul_byte or smaller or context_choice"` | pre-merge |
| O5 verify Job | `verify_job` | pre-merge |

## Steps

1. Add the test first and see it fail. Then make these changes.
   - `providers/__init__.py`: `functools`, `logging` and `Path` imports,
     `_MAX_ARGV_PROMPT_BYTES`, the four class attributes,
     `__init_subclass__` and `_with_org_context` on `BaseLLMProvider`.
   - `core/client.py`: `_org_context_text(project_dir, max_bytes=None)`.
   - `providers/factory.py`: set `_org_context_dir` in `_instantiate`.
   - `providers/types.py` and the two mixins: the cap.
   - `claude.py`: `_org_context_in_system_prompt`. `copilot_agentic.py`:
     `_prompt_in_argv`.
   - `agents/verify_dispatch.py`: the name in `_SDK_PASSTHROUGH_ENV`.
   - `docs/environment-reference.md`, the `TFACTORY_ORG_CONTEXT` row: who gets
     the pack, the two limits, the `run.py` callers, the verify Job.
   - `CHANGELOG.md`, under `## Unreleased` / `### Fixed`: one line.

   red: `pytest tests/test_org_context_providers.py` on the old code.
   Check: the commands in the table and the Tests section.
   Deps: none
   Traps: each mixin must stay left of `BaseLLMProvider` in the class bases, or
   its cap is lost. Do not edit `factory_common/` (vendored). Run ruff on
   `providers/__init__.py`: it wraps the long local import.
   Skills: none

## Post-merge

1. Nothing. The setting is off by default.

## Tests

`pytest tests/test_org_context_providers.py tests/test_org_context_prompt.py`
and the evaluator, gen-functional, planner, follow-up, QA loop and provider
tests, and `tests/test_verify_dispatch.py`. No network and no real provider:
`query()` only stores the prompt.

`ruff check` and `ruff format --check` on the changed Python files, and no new
`mypy --strict` errors in the changed source files.

## Rollback

Revert the commit, or set `TFACTORY_ORG_CONTEXT` off.

## Deviations

- The Job's setting (`agents/verify_dispatch.py`) was merged on its own as
  #1896, so this change does not touch that file. Its test here stays.
- Codex keeps one session open over several prompts. The pack goes only in the
  first one (found in the code review).

## Evidence

- 1 red: `pytest tests/test_org_context_providers.py` with the code of dev → 17 failed, 9 passed
- 1: a8a70261
- 1: `python scripts/ratchet_lint.py --base origin/dev` → passed
- O1: `pytest tests/test_org_context_providers.py` → 27 passed
- O2: `pytest tests/test_org_context_providers.py` → 27 passed
- O3: `pytest tests/test_org_context_providers.py` → 27 passed
- O4: `pytest tests/test_org_context_providers.py` → 27 passed
- O5: `pytest tests/test_org_context_providers.py` → 27 passed
- 1: `pytest` on the 40 related files → 1208 passed, 3 skipped

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 low plan/2026-12-24-1893-org-context-all-providers.md:64-68 (and apps/backend/core/client.py:97,186-202): Importing `core.client.should_use_org_context` inside `_with_org => rejected: the SDK is a hard dependency of the backend; one function decides the setting
- agy-plan r1 F2 low plan/2026-12-24-1893-org-context-all-providers.md:65,127 (and apps/web-server/factory_common/org_context.py:257-269): `build_org_context(..., max_bytes=...)` runs `ma => rejected: the tried code already leaves the argument out when it is None
- agy-plan r1 F3 low plan/2026-12-24-1893-org-context-all-providers.md:74-76,97-99 (and apps/web-server/factory_common/org_context.py:260-300): `SMALL_CONTEXT_PACK_BYTES = 16_000` only ca => rejected: accepted, bounded and named in the risks
- agy-plan r1 F4 low plan/2026-12-24-1893-org-context-all-providers.md:59-62 (and apps/backend/agents/review_lane.py:61-65,134-136): For non-Claude providers, `review_lane.py` reuses `gen => rejected: nothing reads the contract by position
- agy-diff r1: 3 findings
- agy-diff r1 F1 medium apps/backend/providers/__init__.py:117-120 (and apps/backend/providers/codex_agentic.py:296-298,337-339): On a second `query()` in the same `CodexAgenticProvider`  => fixed (914e60fc47)
- agy-diff r1 F2 low apps/backend/providers/__init__.py:110-122: `BaseLLMProvider.__init_subclass__` wraps every class that defines `query` in its own `__dict__`; if a future subclass of  => rejected: no provider subclasses another one
- agy-diff r1 F3 low tests/test_org_context_providers.py:93-99: `test_claude_gets_the_pack_in_the_system_prompt_only` calls `provider._with_org_context(TASK)` on `ClaudeProvider.__new__(C => rejected: the wrapper calls the tested method; no real Claude client in tests

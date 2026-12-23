---
status: approved
issue: 1787
spec: spec/2026-12-12-1787-org-context-pack.md
tiers:
  1: "standard — mechanical byte copy, pin bump and README bullets, three files; checked by cmp, grep and the drift gate"
  2: "standard — local new logic in one file (flag, two helpers, a guarded import path) with a new regression test"
  3: "light — one table row and one commented line in two docs files, checked by grep"
reviewers:
  - claude (plan) # steps 1 and 2 are standard, so the plan gets one review (the manager's)
  - claude (diff) # a fresh Opus agent reviews the diff against this plan, not the manager's own session
files:
  - apps/web-server/factory_common/org_context.py # byte copy from the hub
  - apps/web-server/factory_common/.hub-sha
  - apps/web-server/factory_common/README.md # module list and consumers
  - apps/backend/core/client.py
  - tests/test_org_context_prompt.py
  - docs/environment-reference.md
  - .env.example
  - plan/2026-12-12-1787-org-context-pack.md
dependencies:
  - apps/web-server/factory_common/.hub-sha # hub pin moves to a commit that holds org_context.py
---

# Plan: the agent prompt can carry the repository's org context pack

TFactory, branch `feat/1787-org-context-pack` off `dev`. The PR says `Closes #1787`. No step is handed off: the three steps are sequential and stay with the team lead. The decisions mirror AIFactory#2331; the one TFactory-specific decision is "Import path" (the same fail-soft rule as PFactory#1198).

## Decisions carried from the spec

- **Vendoring.** `org_context.py` is copied byte for byte from the hub (`shared/factory-common/factory_common/org_context.py`) into `apps/web-server/factory_common/`, TFactory's only copy of the package. `.hub-sha` there moves from `b3844b8b224d1ec198afd7a77221eb67b45fe217` to a hub `main` commit that holds the module (hub `main` at the time step 1 runs; `b9936d513da67b65461488a0aa95e9e922545f44` at plan review on 2026-12-12; the pin actually used is recorded under Deviations). Between those two commits the only change under the hub's `factory_common/` is the new file. `__init__.py` does not change. The drift workflow, `ruff.toml` and `scripts/ratchet_lint.py` do not change: the hub file passes TFactory's ruff and `mypy --strict` bar as it is.
- **Flag.** `TFACTORY_ORG_CONTEXT`, on only when its value is `true` (case-insensitive), read from the backend process environment. Off by default. Not added to the project `.tfactory/.env` allowlist (`apps/web-server/server/utils/project_env.py`); no settings toggle.
- **Wiring.** In `apps/backend/core/client.py`:
  - `should_use_org_context()` sits next to `should_use_claude_md()` (line 496).
  - A module-level `_system_prompt(base_instructions: str, project_dir: Path, model: str | None) -> str` takes over the block from "Include CLAUDE.md if enabled and present" to the end of the `build_cached_system_str` call (lines 978-998), the three `CLAUDE.md` prints and the bare `print()` included. `create_client` calls it and keeps the name `base_prompt`.
  - Flag off: today's path, byte-identical output.
  - Flag on: `CLAUDE.md` is not loaded separately, whatever `USE_CLAUDE_MD` says. The pack text, or `None`, goes to `build_cached_system_str` as `project_context`; `claude_md_content` is `None`. The status is `Org context: <n> source(s) in system prompt` or `Org context: no org files found`.
  - Console output: each branch sets a status string, and one `print(f"   - {status}")` follows, then the same bare `print()` that follows the `CLAUDE.md` status line today. The text on the flag-off path is unchanged (`CLAUDE.md: included in system prompt`, `CLAUDE.md: not found in project root`, `CLAUDE.md: disabled by project settings`); the flag-on path prints exactly its status line and one blank line. One `print` for the status keeps the file's `T201` count from rising under the ratchet.
  - The result of `build_cached_system_str` is bound to a local annotated `str` before it is returned (the function is `Any` to mypy under the shared config).
- **Import path.** One vendored copy, under `apps/web-server`; the backend has none and gets none. A module-level `_org_context_text(project_dir: Path) -> tuple[str | None, int] | None` in `client.py`, called only on the flag-on path:
  - does `from factory_common.org_context import build_org_context` inside the function; on `ImportError` it returns `None` ("unavailable");
  - otherwise calls `build_org_context(project_dir)` with no `branch_rules` and returns `(pack.text, len(pack.sources))`, or `(None, 0)` when it returns `None`.
  - When it returns `None`, `_system_prompt` prints `   - Org context: unavailable (factory_common is not importable)` and then runs the flag-off path unchanged (its own status line and the bare `print()`), so the prompt equals the flag-unset prompt and the run goes on.
  - `sys.path` is never changed. Nothing is imported when the flag is off.
  - Consequence: the pack reaches agent stages that run inside the web-server process, where `apps/web-server` is the import root. In an `apps/backend/run.py` child or a backend CLI run without `apps/web-server` on its path the flag has no effect; the console line and the docs row say so.
- **`apps/backend/core/cache.py` is not changed.** `project_context` already exists and renders under `# Project Context` in the static prefix.
- **Not in this task:** branch rules, a settings toggle, a second vendored copy under `apps/backend`, a drift-gate change, any `sys.path` change, AIFactory and PFactory.
- **README.** The module list in `apps/web-server/factory_common/README.md` names five modules after this change: `logsafe`, `secrets`, `http`, `url_safety`, `org_context`. It gains `url_safety` (already vendored, missing from the list) and `org_context`. "Consumers in this repo" gains one sentence: the backend imports `org_context` from this copy when `TFACTORY_ORG_CONTEXT` is on and the process can import it.
- **Known behaviour while the flag is on.** `CLAUDE.md` is handled by the pack, which changes four things. The docs row and the PR body name all four:
  - (a) bytes past 16,000 are dropped, with a `[truncated: CLAUDE.md cut at 16000 bytes]` line;
  - (b) the text is passed through `redact()` and the pack's own tags in it are escaped;
  - (c) it is framed as reference material under `# Project Context`, not as instructions under `# Project Instructions (from CLAUDE.md)`;
  - (d) it is included even when `USE_CLAUDE_MD` is unset.
- **Branch rules** are deferred to a follow-up issue, filed when the PR opens (see Post-merge).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 With the flag unset the system prompt is byte-identical to today's, with USE_CLAUDE_MD on and off | two flag-off tests in tests/test_org_context_prompt.py comparing against literal expected strings | pre-merge |
| O2 With the flag on and CONTRIBUTING.md plus CODEOWNERS in the repo the prompt holds the pack with both files | flag-on test: org-context tag and both file texts present, before the base instructions | pre-merge |
| O3 With the flag on CLAUDE.md text appears exactly once, also with USE_CLAUDE_MD=true | flag-on test: marker string counted once, Project Instructions heading absent; plus the cap test: a 20 KB CLAUDE.md gives the line [truncated: CLAUDE.md cut at 16000 bytes] | pre-merge |
| O4 With the flag on and none of the pack's files the prompt is the base instructions alone | flag-on test on an empty temp repo | pre-merge |
| O5 The vendored copy holds org_context.py byte-identical to the hub at a pin on hub main | cmp against the hub file at the pinned commit, the ancestor check, and the factory_common drift check on the PR | pre-merge |
| O6 With the flag on in a process that cannot import the builder the prompt is the same as with the flag unset and client creation does not fail | flag-on test with factory_common.org_context made unimportable: result equals the flag-off literal and the console shows the unavailable line | pre-merge |

## Steps

Shared setup for every command below:

```bash
cd /tmp/claude-1000/s/923992629301/scratchpad/wt/tf3866 || exit 1
V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
HUB=/mnt/code/Source-home/GitHub/Factory
```

1. **Re-vendor.** `git -C $HUB fetch -q origin`, then `PIN=$(git -C $HUB rev-parse origin/main)`. Confirm the hub diff is still one file: `git -C $HUB diff --stat b3844b8b224d1ec198afd7a77221eb67b45fe217 $PIN -- shared/factory-common/factory_common/` must list only `org_context.py`; if it lists more, stop and report. Write `git -C $HUB show $PIN:shared/factory-common/factory_common/org_context.py` to `apps/web-server/factory_common/org_context.py`. Write `$PIN` (40 hex characters and a newline) to `apps/web-server/factory_common/.hub-sha`. In `apps/web-server/factory_common/README.md`, after the `factory_common.http` bullet, add a `factory_common.url_safety` bullet (the SSRF guard `assert_safe_outbound_url()`) and a `factory_common.org_context` bullet (`build_org_context()`, the bounded, redacted org context prompt section with a digest); under "Consumers in this repo" add: "`apps/backend/core/client.py` imports `factory_common.org_context` from this copy when `TFACTORY_ORG_CONTEXT` is on and the process can import it (agent stages run inside the web-server); elsewhere the flag has no effect."
   → verify by:
   ```bash
   PIN=$(cat apps/web-server/factory_common/.hub-sha)
   git -C $HUB show $PIN:shared/factory-common/factory_common/org_context.py | cmp - apps/web-server/factory_common/org_context.py
   git -C $HUB merge-base --is-ancestor $PIN origin/main
   env -u PYTHONPATH PYTHONPATH=apps/web-server $V/python -c "from factory_common.org_context import build_org_context"
   grep -c '^- `factory_common\.' apps/web-server/factory_common/README.md
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   ```
   The first three exit 0 with no output; the `grep` prints 5; the ratchet says PASSED (run it after the step's commit: it reads `origin/dev...HEAD`).
   Deps: none
   Traps: never edit or format the vendored file (`ruff.toml` excludes the directory from the format gate); the pin must be a commit on hub `main` (`.github/scripts/assert-hub-pin-on-main.sh`); the file and the pin move in one commit; if the ratchet flags the vendored file, stop and report, because the fix belongs in the hub.

2. **Flag, helpers and tests.** Write `tests/test_org_context_prompt.py` first, with the header of `tests/test_agent_env_sites.py` (insert `apps/backend` and `apps/web-server` into `sys.path`; no module-local SDK mock, `tests/conftest.py` owns the stand-in), then `from core import client`. Each test uses `tmp_path` as the repo, `monkeypatch.setenv`/`delenv` for `TFACTORY_ORG_CONTEXT` and `USE_CLAUDE_MD`, calls `client._system_prompt("BASE_MARK", tmp_path, None)`, and is typed (`-> None`, `tmp_path: Path`, `monkeypatch: pytest.MonkeyPatch`, `capsys: pytest.CaptureFixture[str]` where used):
   - flag unset, `USE_CLAUDE_MD` unset → result `== "BASE_MARK"`; `capsys` output `== "   - CLAUDE.md: disabled by project settings\n\n"`;
   - flag unset, `USE_CLAUDE_MD=true`, `CLAUDE.md` holding `hello` → result `== "# Project Instructions (from CLAUDE.md)\n\nhello\n\nBASE_MARK"`;
   - flag unset, `USE_CLAUDE_MD=true`, no `CLAUDE.md` → result `== "BASE_MARK"`; `capsys` output `== "   - CLAUDE.md: not found in project root\n\n"`;
   - flag on, `CONTRIBUTING.md` holding `CONTRIB_MARK` and `CODEOWNERS` holding `OWNERS_MARK` → result contains `<org-context>` and both markers, each at an index below `result.rindex("BASE_MARK")`, and ends with `BASE_MARK`; `capsys` output `== "   - Org context: 2 source(s) in system prompt\n\n"`;
   - flag on, `USE_CLAUDE_MD=true`, `CLAUDE.md` holding `CLAUDE_MARK` → `result.count("CLAUDE_MARK") == 1` and `"Project Instructions (from CLAUDE.md)"` not in the result;
   - flag on, a 20,000-byte `CLAUDE.md` → result contains the line `[truncated: CLAUDE.md cut at 16000 bytes]`;
   - flag on, empty repo → result `== "BASE_MARK"`; `capsys` output `== "   - Org context: no org files found\n\n"`;
   - flag on, `USE_CLAUDE_MD=true`, `CLAUDE.md` holding `hello`, after `monkeypatch.setitem(sys.modules, "factory_common.org_context", None)` (the import then raises `ImportError`) → result `== "# Project Instructions (from CLAUDE.md)\n\nhello\n\nBASE_MARK"`; `capsys` output `== "   - Org context: unavailable (factory_common is not importable)\n   - CLAUDE.md: included in system prompt\n\n"`.

   Run the tests and keep the failing output for the red line (`_system_prompt` does not exist yet). Then change `apps/backend/core/client.py` as the wiring and import-path decisions say: add `should_use_org_context()` after `should_use_claude_md()`, add `_org_context_text` and `_system_prompt` at module level, and replace lines 978-998 in `create_client` with `base_prompt = _system_prompt(_base_instructions, project_dir, model)`. Use one status `print` and a `str` local for the result, as the wiring decision says. The lazy import carries `# type: ignore[import-not-found]  # noqa: PLC0415`, as `apps/backend/agents/verify_dispatch.py:1215` does; assign `pack.text` and `len(pack.sources)` to locals annotated `str` and `int` before returning them. Run again.
   → verify by:
   ```bash
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_org_context_prompt.py tests/test_cache_blocks.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   $V/ruff format --check apps/backend/core/client.py tests/test_org_context_prompt.py
   ```
   The tests pass; the ratchet says PASSED (after the step's commit); format is clean.
   Red run: the pytest command before the `client.py` change fails on every test in `tests/test_org_context_prompt.py` with `AttributeError` for `_system_prompt`.
   Deps: 1
   Traps: the flag-off console text must stay exactly as today (three possible `CLAUDE.md` lines, then one blank line), now through the single status `print`; `create_client` passes its existing `model` and `project_dir` values; `from core.cache import build_cached_system_str` stays a local import, moved into `_system_prompt`; do not touch `core/cache.py`; if mypy reports an unused `type: ignore` on the lazy import, remove that ignore and no other; the new test file lives in `tests/` (a collected path) and is not a production module; new test functions need `-> None` and typed arguments.

3. **Docs.**
   - In `docs/environment-reference.md`, directly under the `USE_CLAUDE_MD` row (line 368), add:
     `| `TFACTORY_ORG_CONTEXT` | off | No | Default OFF | Inject the repository's org context pack (CONTRIBUTING, CODEOWNERS, AGENTS.md, CLAUDE.md, PR and issue templates, ADRs) into the agent context as reference material (`true` to enable). While on it replaces the `USE_CLAUDE_MD` injection: `CLAUDE.md` is included even when `USE_CLAUDE_MD` is unset, is cut at 16,000 bytes, is redacted and tag-escaped, and appears under `# Project Context` instead of `# Project Instructions`. No effect in a process that cannot import `factory_common` (a backend run without `apps/web-server` on its import path). | `core/client.py` |`
   - In `.env.example`, directly under the `USE_CLAUDE_MD` line (line 255), add:
     `# TFACTORY_ORG_CONTEXT=false   # org context pack in agent context; replaces USE_CLAUDE_MD while on`
   → verify by: `grep -c 'TFACTORY_ORG_CONTEXT' docs/environment-reference.md .env.example` → `1` for each file
   Deps: 2
   Traps: the docs table has six columns; keep the row in that shape.

## Post-merge

1. No deploy and no configuration: the flag is off by default.
2. Follow-up, filed when the PR opens and linked from the PR body: a TFactory issue to pass `branch_rules` to `build_org_context`.

## Tests

The commands under steps 1 to 3, all green, plus the `factory_common drift` check on the PR.

## Rollback

Revert the merge commit. The old pin and module set come back together.

## Deviations

- **Step 1: the pin is `b9936d513da67b65461488a0aa95e9e922545f44`,** hub `main` when the step ran (plan review r1 F6). The spec names `46b35a7f1f8c76a60fc3d0ef20aa70b1775b5df5`, hub `main` when it was written. `org_context.py` is identical at both, and between the old pin and this one the only change under the hub's `factory_common/` is that file.
- **Step 2: the lazy import has no `type: ignore`.** The ratchet's mypy run puts sibling packages on its path, so `factory_common` resolves and the ignore was reported as unused (+1 error). Removed, as the step's trap says.
- **Step 2: eight tests, not seven.** The plan review's F5 case (flag off, `USE_CLAUDE_MD=true`, no `CLAUDE.md`) is its own test.

## Evidence

- 1: `git -C $HUB show $(cat apps/web-server/factory_common/.hub-sha):shared/factory-common/factory_common/org_context.py | cmp - apps/web-server/factory_common/org_context.py` → no output, exit 0 (pin b9936d513da67b65461488a0aa95e9e922545f44)
- 1: `git -C $HUB merge-base --is-ancestor $(cat apps/web-server/factory_common/.hub-sha) origin/main` → exit 0
- 1: `grep -c '^- .factory_common\.' apps/web-server/factory_common/README.md` → 5
- 1: `PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- 2: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_org_context_prompt.py tests/test_cache_blocks.py` → 36 passed
- 2: `PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- 2: `$V/ruff format --check apps/backend/core/client.py tests/test_org_context_prompt.py` → 2 files already formatted
- 3: `grep -c 'TFACTORY_ORG_CONTEXT' docs/environment-reference.md .env.example` → docs/environment-reference.md:1 and .env.example:1
- 2 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_org_context_prompt.py` (before the client.py change) → 8 failed: AttributeError: module 'core.client' has no attribute '_system_prompt'
- O1: `pytest tests/test_org_context_prompt.py -q -k flag_off` → 4 passed (the three flag-off tests and the fallback test)
- O2: `pytest tests/test_org_context_prompt.py -q -k includes_pack_before_base` → 1 passed
- O3: `pytest tests/test_org_context_prompt.py -q -k "claude_md_once or caps_claude_md"` → 2 passed
- O4: `pytest tests/test_org_context_prompt.py -q -k empty_repo` → 1 passed
- O5: `git -C $HUB show $(cat apps/web-server/factory_common/.hub-sha):shared/factory-common/factory_common/org_context.py | cmp - apps/web-server/factory_common/org_context.py` → no output, exit 0; the pin b9936d513da67b65461488a0aa95e9e922545f44 is an ancestor of hub origin/main
- O6: `pytest tests/test_org_context_prompt.py -q -k unimportable_builder` → 1 passed

## Review triage

- claude-plan r1: 6 findings
- claude-plan r1 F1 appending apps/web-server to sys.path would change verify_pipeline._record_terminal and verify_dispatch._job_store behaviour => fixed (plan)
- claude-plan r1 F2 agents started as run.py children are not reached by the flag => rejected: accepted limit, documented in the plan and the docs row
- claude-plan r1 F3 no local test of the 64 KB cap and redaction => rejected: covered by the hub's tests through the byte-exact copy
- claude-plan r1 F4 reviewers entry said the manager session reviews the diff => fixed (plan)
- claude-plan r1 F5 no console test for the flag-off "not found in project root" line => fixed (plan)
- claude-plan r1 F6 hub main moved from 46b35a7 to b9936d5 => fixed (plan)
- claude-diff r1: 2 findings
- claude-diff r1 F1 files: omits the intent and spec files that are in the diff => rejected: workflow artifacts, which the artifact gate counts outside files:
- claude-diff r1 F2 _org_context_text catches only ImportError, so another import-time error or a builder bug would fail client creation => rejected: accepted design; the vendored builder wraps its reads in except OSError and documents that repository content never makes it raise

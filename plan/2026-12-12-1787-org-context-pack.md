---
status: draft
issue: 1787
spec: spec/2026-12-12-1787-org-context-pack.md
tiers:
  1: "standard — mechanical byte copy and pin bump of a 305-line file; checked by cmp and the drift gate"
  2: "standard — local new logic in one file (flag, two helpers, a guarded import path) with a new regression test"
  3: "light — one table row and one commented line in two docs files, checked by grep"
reviewers:
  - claude (plan) # steps 1 and 2 are standard, so the plan gets one review (the manager's)
  - claude (diff) # the manager session reviews the diff against this plan
files:
  - apps/web-server/factory_common/org_context.py # byte copy from the hub
  - apps/web-server/factory_common/.hub-sha
  - apps/backend/core/client.py
  - tests/test_org_context_prompt.py
  - docs/environment-reference.md
  - .env.example
  - plan/2026-12-12-1787-org-context-pack.md
dependencies:
  - apps/web-server/factory_common/.hub-sha # hub pin moves to a commit that holds org_context.py
---

# Plan: the agent prompt can carry the repository's org context pack

TFactory, branch `feat/1787-org-context-pack` off `dev`. The PR says `Closes #1787`. No step is handed off: the three steps are sequential and stay with the team lead. The decisions mirror AIFactory#2331; the one TFactory-specific decision is "Import path".

## Decisions carried from the spec

- **Vendoring.** `org_context.py` is copied byte for byte from the hub (`shared/factory-common/factory_common/org_context.py`) into `apps/web-server/factory_common/`, TFactory's only copy of the package. `.hub-sha` there moves from `b3844b8b224d1ec198afd7a77221eb67b45fe217` to a hub `main` commit that holds the module (`46b35a7f1f8c76a60fc3d0ef20aa70b1775b5df5` on 2026-12-12). Between those two commits the only change under the hub's `factory_common/` is the new file. `__init__.py` does not change. The drift workflow, `ruff.toml` and `scripts/ratchet_lint.py` do not change: the hub file passes TFactory's ruff and `mypy --strict` bar as it is.
- **Flag.** `TFACTORY_ORG_CONTEXT`, on only when its value is `true` (case-insensitive), read from the backend process environment. Off by default. Not added to the project `.tfactory/.env` allowlist (`apps/web-server/server/utils/project_env.py`); no settings toggle.
- **Wiring.** In `apps/backend/core/client.py`:
  - `should_use_org_context()` sits next to `should_use_claude_md()` (line 496).
  - A module-level `_system_prompt(base_instructions: str, project_dir: Path, model: str | None) -> str` takes over the block from "Include CLAUDE.md if enabled and present" to the end of the `build_cached_system_str` call (lines 978-998), the three `CLAUDE.md` prints and the bare `print()` included. `create_client` calls it and keeps the name `base_prompt`.
  - Flag off: today's path, byte-identical output.
  - Flag on: `CLAUDE.md` is not loaded separately, whatever `USE_CLAUDE_MD` says. The pack text, or `None`, goes to `build_cached_system_str` as `project_context`; `claude_md_content` is `None`. One line is printed, `   - Org context: <n> source(s) in system prompt` or `   - Org context: no org files found`, then the bare `print()`.
- **Import path.** The backend has no `factory_common`. A module-level `_org_context_text(project_dir: Path) -> tuple[str | None, int]` in `client.py`, called only on the flag-on path:
  - tries `from factory_common.org_context import build_org_context`;
  - on `ImportError`, appends `str(Path(__file__).resolve().parents[2] / "web-server")` to `sys.path` and imports again (a second failure propagates);
  - calls `build_org_context(project_dir)` with no `branch_rules` and returns `(pack.text, len(pack.sources))`, or `(None, 0)` when it returns `None`.
  - `append`, never `insert`. Nothing is imported and `sys.path` is untouched when the flag is off.
- **`apps/backend/core/cache.py` is not changed.** `project_context` already exists and renders under `# Project Context` in the static prefix.
- **Not in this task:** branch rules, a settings toggle, a second vendored copy under `apps/backend`, AIFactory and PFactory.
- **Known behaviour while the flag is on:** `CLAUDE.md` is presented as reference material and capped at 16,000 bytes by the pack. The docs row says so.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 With the flag unset the system prompt is byte-identical to today's, with USE_CLAUDE_MD on and off | two flag-off tests in tests/test_org_context_prompt.py comparing against literal expected strings | pre-merge |
| O2 With the flag on and CONTRIBUTING.md plus CODEOWNERS in the repo the prompt holds the pack with both files | flag-on test: org-context tag and both file texts present, before the base instructions | pre-merge |
| O3 With the flag on CLAUDE.md text appears exactly once, also with USE_CLAUDE_MD=true | flag-on test: marker string counted once, Project Instructions heading absent | pre-merge |
| O4 With the flag on and none of the pack's files the prompt is the base instructions alone | flag-on test on an empty temp repo | pre-merge |
| O5 The vendored copy holds org_context.py byte-identical to the hub at a pin on hub main | cmp against the hub file at the pinned commit, the ancestor check, and the factory_common drift check on the PR | pre-merge |
| O6 With the flag on a backend process without apps/web-server on its import path still builds the pack | flag-on test that strips web-server entries from sys.path and factory_common from sys.modules first | pre-merge |

## Steps

Shared setup for every command below:

```bash
cd /tmp/claude-1000/s/923992629301/scratchpad/wt/tf3866 || exit 1
V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
HUB=/mnt/code/Source-home/GitHub/Factory
```

1. **Re-vendor.** `git -C $HUB fetch -q origin`, then `PIN=$(git -C $HUB rev-parse origin/main)`. Confirm the hub diff is still one file: `git -C $HUB diff --stat b3844b8b224d1ec198afd7a77221eb67b45fe217 $PIN -- shared/factory-common/factory_common/` must list only `org_context.py`; if it lists more, stop and report. Write `git -C $HUB show $PIN:shared/factory-common/factory_common/org_context.py` to `apps/web-server/factory_common/org_context.py`. Write `$PIN` (40 hex characters and a newline) to `apps/web-server/factory_common/.hub-sha`.
   → verify by:
   ```bash
   PIN=$(cat apps/web-server/factory_common/.hub-sha)
   git -C $HUB show $PIN:shared/factory-common/factory_common/org_context.py | cmp - apps/web-server/factory_common/org_context.py
   git -C $HUB merge-base --is-ancestor $PIN origin/main
   env -u PYTHONPATH PYTHONPATH=apps/web-server $V/python -c "from factory_common.org_context import build_org_context"
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   ```
   The first three exit 0 with no output; the ratchet says PASSED (run it after the step's commit: it reads `origin/dev...HEAD`).
   Deps: none
   Traps: never edit or format the vendored file (`ruff.toml` excludes the directory from the format gate); the pin must be a commit on hub `main` (`.github/scripts/assert-hub-pin-on-main.sh`); the file and the pin move in one commit; if the ratchet flags the vendored file, stop and report, because the fix belongs in the hub.

2. **Flag, helpers and tests.** Write `tests/test_org_context_prompt.py` first, with the header of `tests/test_cache_blocks.py` (insert `apps/backend` into `sys.path`; no module-local SDK mock, `tests/conftest.py` owns the stand-in), then `from core import client`. Each test uses `tmp_path` as the repo, `monkeypatch.setenv`/`delenv` for `TFACTORY_ORG_CONTEXT` and `USE_CLAUDE_MD`, calls `client._system_prompt("BASE", tmp_path, None)`, and is typed (`-> None`, `tmp_path: Path`, `monkeypatch: pytest.MonkeyPatch`):
   - flag unset, `USE_CLAUDE_MD` unset → result `== "BASE"`;
   - flag unset, `USE_CLAUDE_MD=true`, `CLAUDE.md` holding `hello` → result `== "# Project Instructions (from CLAUDE.md)\n\nhello\n\nBASE"`;
   - flag on, `CONTRIBUTING.md` and `CODEOWNERS` with distinct marker strings → result contains `<org-context>` and both markers, each at an index below that of `BASE`, and ends with `BASE`;
   - flag on, `USE_CLAUDE_MD=true`, `CLAUDE.md` holding a marker → `result.count(marker) == 1` and `"Project Instructions (from CLAUDE.md)"` not in the result;
   - flag on, empty repo → result `== "BASE"`;
   - flag on, `CONTRIBUTING.md` present, after `monkeypatch.setattr(sys, "path", [p for p in sys.path if not p.rstrip("/").endswith("apps/web-server")])` and `monkeypatch.delitem(sys.modules, name)` for every name equal to `factory_common` or starting with `factory_common.` → result contains `<org-context>`.

   Run the tests and keep the failing output for the red line (`_system_prompt` does not exist yet). Then change `apps/backend/core/client.py` as the wiring and import-path decisions say: add `import sys` to the top-level imports (it is not imported today), add `should_use_org_context()` after `should_use_claude_md()`, add `_org_context_text` and `_system_prompt` at module level, and replace lines 978-998 in `create_client` with `base_prompt = _system_prompt(_base_instructions, project_dir, model)`. Both lazy imports carry `# type: ignore[import-not-found]  # noqa: PLC0415`, as `apps/backend/agents/verify_dispatch.py:1215` does; assign `pack.text` and `len(pack.sources)` to locals annotated `str` and `int` before returning them. Run again.
   → verify by:
   ```bash
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_org_context_prompt.py tests/test_cache_blocks.py
   env -u PYTHONPATH PYTHONPATH=apps/backend $V/python -m pytest -q -p no:cacheprovider tests/test_org_context_prompt.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   $V/ruff format --check apps/backend/core/client.py tests/test_org_context_prompt.py
   ```
   Both pytest runs pass (the second has no `apps/web-server` on the path, so every flag-on test goes through the fallback); the ratchet says PASSED (after the step's commit); format is clean.
   Red run: the first pytest command before the `client.py` change fails on every test in `tests/test_org_context_prompt.py` with `AttributeError` for `_system_prompt`.
   Deps: 1
   Traps: the three `CLAUDE.md` prints and the bare `print()` move with the block, unchanged, so the flag-off console output stays the same; `create_client` passes its existing `model` and `project_dir` values; `from core.cache import build_cached_system_str` stays a local import, moved into `_system_prompt`; do not touch `core/cache.py`; if mypy reports an unused `type: ignore` on the lazy import, remove that ignore and no other; the new test file lives in `tests/` (a collected path) and is not a production module; new test functions need `-> None` and typed arguments.

3. **Docs.**
   - In `docs/environment-reference.md`, directly under the `USE_CLAUDE_MD` row (line 368), add:
     `| `TFACTORY_ORG_CONTEXT` | off | No | Default OFF | Inject the repository's org context pack (CONTRIBUTING, CODEOWNERS, AGENTS.md, CLAUDE.md, PR and issue templates, ADRs) into the agent context as reference material (`true` to enable). While on it replaces the `USE_CLAUDE_MD` injection, and `CLAUDE.md` is capped at 16,000 bytes. | `core/client.py` |`
   - In `.env.example`, directly under the `USE_CLAUDE_MD` line (line 255), add:
     `# TFACTORY_ORG_CONTEXT=false   # org context pack in agent context; replaces USE_CLAUDE_MD while on`
   → verify by: `grep -c 'TFACTORY_ORG_CONTEXT' docs/environment-reference.md .env.example` → `1` for each file
   Deps: 2
   Traps: the docs table has six columns; keep the row in that shape.

## Post-merge

None. The flag is off by default; nothing is deployed or configured.

## Tests

The commands under steps 1 to 3, all green, plus the `factory_common drift` check on the PR.

## Rollback

Revert the merge commit. The old pin and module set come back together.

## Deviations

None yet.

## Evidence

## Review triage

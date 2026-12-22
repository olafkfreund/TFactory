---
status: approved
issue: 1787
intent: intent/2026-12-12-1787-org-context-pack.md
---

# Spec: the agent prompt can carry the repository's org context pack

The decisions mirror the AIFactory slice (AIFactory#2331). TFactory differs in one place: it vendors `factory_common` only under `apps/web-server`, so the backend has to reach that copy (see "How the backend reaches the module").

## Design

### Re-vendor `factory_common`

- Copy `shared/factory-common/factory_common/org_context.py` from the hub into `apps/web-server/factory_common/`, byte for byte.
- Set `apps/web-server/factory_common/.hub-sha` to a hub `main` commit that holds the module (today `46b35a7f1f8c76a60fc3d0ef20aa70b1775b5df5`; the old pin is `b3844b8b224d1ec198afd7a77221eb67b45fe217`).
- Between the old pin and hub `main` the only change under `shared/factory-common/factory_common/` is the new file (`git diff --stat` in the hub, checked 2026-12-12), so no other vendored module changes. The hub's `__init__.py` does not import the module, and neither does the copy.
- The drift gate (`.github/workflows/factory-common-drift.yml`) needs no change: it compares the copy's `*.py` set with the hub's at the pin.
- The file is new Python under `apps/web-server`, so the ratchet gates it. It passes TFactory's bar as it is: `ruff check --config standards/ruff.toml` and `mypy --strict` with `standards/mypy.ini` are clean on the hub file (checked 2026-12-12). No `VENDORED_SKIP` entry is added.

### Flag and wiring in `apps/backend/core/client.py`

- `should_use_org_context()` next to `should_use_claude_md()` (line 496): true only when `TFACTORY_ORG_CONTEXT` is `true` (case-insensitive), the same rule as `USE_CLAUDE_MD`.
- A new module-level helper `_system_prompt(base_instructions, project_dir, model) -> str` takes over the block that `create_client` runs today from "Include CLAUDE.md if enabled and present" to the `build_cached_system_str` call (lines 978-998), prints included. `create_client` calls it. The move is what makes the prompt testable without building a client.
- In the helper:
  - flag off: today's code path, unchanged (`CLAUDE.md` only when `USE_CLAUDE_MD` is on);
  - flag on: `CLAUDE.md` is not loaded separately, whatever `USE_CLAUDE_MD` says. `build_org_context(project_dir)` is called with no `branch_rules`; its `.text` (or nothing, when it returns `None`) is passed to `build_cached_system_str` as `project_context`. One status line is printed: the number of sources included, or "no org files found".
- `apps/backend/core/cache.py` is not changed. `project_context` is an existing parameter that `create_client` does not use today; it renders the text under a `# Project Context` heading in the static prefix, before the base instructions. The existing prefix hash then covers the pack. The pack text is deterministic for a given repository state, so the prefix stays stable between sessions; that is the "cache by digest" the hub plan asks for, with no second cache.

### How the backend reaches the module

- The backend has no `factory_common` package, and this task adds none. `create_client` runs in two kinds of process:
  - inside the web-server, for the agent stages it runs inline (the ones `server/main.py` drains and reconciles through `agents.liveness_sweep`); there `apps/web-server` is the import root and `factory_common` resolves;
  - in an `apps/backend/run.py` child or a backend CLI run, where `apps/web-server` is not reliably on the import path.
- A small module-level function in `client.py`, `_org_context_text(project_dir) -> tuple[str | None, int] | None`, does `from factory_common.org_context import build_org_context` inside the flag-on path. On `ImportError` it returns `None` ("unavailable"). Otherwise it returns the pack text (or `None` when the repository has none of the files) and the number of sources.
- When it returns `None`, `_system_prompt` prints `   - Org context: unavailable (factory_common is not importable)` and takes the flag-off path: the prompt and the `CLAUDE.md` handling are exactly what they are with the flag unset. The run goes on.
- `sys.path` is never changed. A flag-off run never imports the module.
- Consequence: the pack reaches agents that run inside the web-server process. In a backend child without `apps/web-server` on its path the flag has no effect, and the console line says so.

### Where the flag is read from

The backend process environment: the pod or host environment and `apps/backend/.env`. It is not added to the project `.tfactory/.env` allowlist (`apps/web-server/server/utils/project_env.py`), so a repository cannot switch it on for itself.

### Docs

- One row for `TFACTORY_ORG_CONTEXT` in `docs/environment-reference.md`, under `USE_CLAUDE_MD` (line 368), saying that it replaces the `CLAUDE.md` injection while on and that it has no effect in a process that cannot import `factory_common`.
- One commented line in `.env.example`, under `USE_CLAUDE_MD` (line 255).

## Alternatives rejected

- **A second vendored copy under `apps/backend/factory_common`** (AIFactory's layout). It needs the whole package (six modules, README, pin), a drift gate that checks two directories, a `ruff.toml` exclusion and a second pin to keep equal, all to avoid one guarded path entry. TFactory's gate and README describe one copy on purpose.
- **Vendoring only `org_context.py` into the backend.** The module imports `factory_common.secrets`, and the drift gate refuses a partial module set.
- **Adding `apps/web-server` to the backend's `sys.path`** (front or end, at import time or lazily). It changes import resolution inside the agent process to cover one module, and a missing directory would still need the same fallback.
- **Both injections on together.** `CLAUDE.md` would be in the prompt twice, once as instructions and once as reference material.
- **A new `org_context` parameter on `build_cached_system_str`.** More code and a second function to change (`build_cached_system_blocks`) for a different heading only.
- **Passing the pack as `claude_md_content`.** The heading would read "Project Instructions (from CLAUDE.md)" over text that says it is not instructions.
- **Branch rules now.** `create_client` holds no provider client; fetching protection there adds a network call and a failure path to every agent start.
- **A per-project settings toggle** (`project_env.py` allowlist, settings route, UI). Not needed to prove the wiring, and it would let repository content switch on more repository content in the prompt.

## Risks

- **`CLAUDE.md` changes role while the flag is on.** The pack presents it as reference material, capped at 16,000 bytes, where today it is injected whole as "Project Instructions". An operator who turns the flag on for a repository that relies on a long `CLAUDE.md` gets less of it. The docs row says so; the flag is off by default.
- **Prompt size.** The pack is bounded at 64,000 bytes of file bodies. It sits in the cached static prefix.
- **Untrusted repository text.** Confinement to the checkout, the byte limits, redaction and tag escaping are the hub module's, tested in the hub. This task adds no reader of its own.
- **The flag is silent in some processes.** A backend child without `apps/web-server` on its path gets no pack. The console line and the docs row say so; widening it is a follow-up, not a second copy in this task.
- **mypy on the lazy import.** The ratchet type-checks `client.py` from inside `apps/backend`, where `factory_common` does not resolve. The import carries `# type: ignore[import-not-found]`, as `agents/verify_dispatch.py:1215` does for `server.services`, and the helper reads `.text` and `.sources` into annotated locals so no `Any` leaks out.
- **The helper move.** A slip changes the default prompt for every agent. O1's test pins the flag-off output for both `USE_CLAUDE_MD` values.

## Verification

- O1: unit test of `_system_prompt` with the flag unset: with `USE_CLAUDE_MD` unset the result equals the base instructions; with `USE_CLAUDE_MD=true` and a `CLAUDE.md` in a temp repo it equals `"# Project Instructions (from CLAUDE.md)\n\n<text>\n\n<base>"`.
- O2: unit test with the flag on and a temp repo holding `CONTRIBUTING.md` and `CODEOWNERS`: the result contains `<org-context>` and both files' text, before the base instructions.
- O3: unit test with the flag on, `USE_CLAUDE_MD=true` and a `CLAUDE.md` holding a marker string: the marker occurs once and the "Project Instructions (from CLAUDE.md)" heading is absent.
- O4: unit test with the flag on and an empty temp repo: the result equals the base instructions.
- O5: `cmp` of the vendored `org_context.py` against the hub file at the pinned commit, the pin an ancestor of hub `main`, and the `factory_common drift` check green on the PR.
- O6: unit test with the flag on, `USE_CLAUDE_MD=true`, a `CLAUDE.md` in a temp repo and the builder made unimportable (`sys.modules["factory_common.org_context"] = None`): the result equals the flag-off result for the same repo and the console shows the "unavailable" line.

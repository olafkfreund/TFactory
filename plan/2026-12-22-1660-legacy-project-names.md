---
status: approved
issue: 1660
spec: spec/2026-12-22-1660-legacy-project-names.md
# coders: none. The steps are small and sequential; one session does them all.
tiers:
  1: "heavy - writes the registry and decides which project a reference resolves to, across orgs"
  2: "heavy - the resolver feeds require_project_role, so it picks the project that is authorized"
  3: "standard - one response field and the link match, with regression tests"
  4: "heavy - decides which references resolve at all, before and after the visibility check"
  5: "heavy - closes ways a reference could reach another project"
  6: "standard - one validation on new records, with tests and docs"
reviewers:
  - codex          # plan review (agent-team mode)
  - codex (diff)   # diff review by a provider other than the implementer
files:
  - apps/web-server/server/routes/projects.py
  - apps/web-server/server/routes/execution.py
  - apps/web-server/server/routes/project_authz.py
  - apps/web-server/server/routes/specs.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_mcp_project_create.py
  - tests/test_tfactory_mcp_tools.py
  - tests/test_handover_worktree.py
  - docs/architecture.md
  - docs/technical-spec.md
  - guides/handover-to-tfactory-skill.md
  - techdocs/apis/mcp-server.md
  - techdocs/specs/tfactory-mcp.md
  - apps/web-server/tests/test_project_rename_aliases.py
  - apps/web-server/tests/test_task_status_ingest.py
  - apps/web-server/tests/test_tfactory_tasks_scope.py
  - spec/2026-12-22-1660-legacy-project-names.md
  - apps/frontend-web/src/lib/project-route.ts
  - apps/frontend-web/src/lib/__tests__/project-route.test.ts
  - apps/frontend-web/src/shared/types/project.ts
  - plan/2026-12-22-1660-legacy-project-names.md
dependencies: []
---

# Plan: rename a legacy project and keep its old name working

A project registered before #1661 is stored as `olafkfreund-aifactory-demo`,
while AIFactory and PFactory call it `aifactory-demo`. AIFactory still hands
work over as `olafkfreund-aifactory-demo`, so a plain rename would break it.

Decisions, from the approved spec:

- `PUT /api/projects/{id}` keeps the old name as an alias, and every lookup
  that accepts a name today also accepts an alias.
- No new route, field type or migration code. Records already carry `aliases`
  (`routes/specs.py:286`) and `resolve_project_id`
  (`routes/project_authz.py:313-325`) already reads it. Handback and the MCP
  router need no change.
- References are refused, not guessed (spec section 2a, step 4).
- An old name is never issued again (spec section 2b, steps 1 and 4).
- The production record is renamed once, by hand, after release, with a
  separate owner OK. That is not part of the PR.
- Task routes that take only `<project id>:<spec>` (`resolve_task_project`)
  do not accept a name today and stay as they are.
- A single id across the portals stays with Factory#3857 phase 3.

Rejected: editing `projects.json` by hand (no authorization or collision
check); renaming at startup (unattended, the owner approves the rename);
changing AIFactory (another release, old links still break); making `path`
optional on `PUT`; relying on browser slug reservations.

Accepted risks (owner): clashes already in the data, and reuse of a removed
project's old name, including a browser that sees only one of two clashing
projects opening it from the old link. Also: a 409 or a refused ingest tells a
caller that a name is taken, without an id or owner; a sender using its own
UUID for an unregistered project gets no alias; the `db` project backend is not
covered (these routes refuse it, and `services/project_migration.py:131-141`
drops `aliases`); the registry lock is per process (one server process), and
writers that change no name do not take it.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 On production TFactory the affected project's name and slug are the repository name | Runbook step 5: the registry stores name `aifactory-demo`, `GET /api/projects` shows that name and slug, `/p/aifactory-demo` opens it | post-merge |
| O2 A handover or task reference that uses the old name still reaches the same project | Before merge the tests of steps 1-4; it stays open until runbook step 5 shows the same task count for the old name and both `/p/` links opening that project in a private window | post-merge |
| O3 The TF-3 and TF-6 boxes in #1660 match what was observed | Issue #1660 edited citing the observed output (Post-merge 4) | post-merge |

## Corrections to the spec

The approved spec named `GET /api/spec-tasks?project_id=<name>` for the task
count. No such route exists. The amended spec and this plan use
`GET /api/tfactory/tasks?project_id=<name>` (`server/main.py:632-636`,
`routes/tfactory_tasks.py:385-392` and `:362`).

## Steps

Write each step's test first and see it fail. Do step 4 first: steps 1 and 2
use its helpers. Line numbers are at
`de313ece`; paths without `apps/` are under `apps/web-server/server/`.

1. `routes/projects.py`: rename keeps the old name.
   - Add `_slug(value: str) -> str` holding the expression now at lines
     341-346 (NFKD, lower, runs of non `[a-z0-9]` to `-`, strip `-`; may
     return `""`). `project_to_response` uses `_slug(name) or project_id`.
   - Add a helper that does the rename, called from `update_project` in place
     of lines 828-829 (a helper keeps the ruff complexity ratchet quiet):
     - `old_name = project_data.get("name", Path(project_data["path"]).name)`,
       read **before** the path block at lines 812-826 changes `path`.
     - `new_name = project.name or project_data.get("name") or
       Path(<new path>).name`, so a path change that renames an unnamed record
       is checked too. If it equals `old_name`: behave as today.
     - Raise 400 if the new name is id-shaped (step 4). Do not add an
       id-shaped old name to `aliases`.
     - Compare `_slug(x) or x`. Raise 409 if the new name matches the id, the
       name (or path basename when unnamed) or any alias of **another**
       project, in any org. Detail is "Project name is already taken".
     - `aliases` = existing aliases plus `old_name`, without duplicates, minus
       the new name (so renaming back works). Set `name`.
   - The 409 is raised before `save_projects`, so the file is unchanged. Add no
     `await` between `load_projects` and `save_projects`.
   - `create_project` (lines 723-764) raises 400 when the final name is
     id-shaped and 409 "Project name is already taken" when its slug is any
     project's alias slug, before anything is saved.
   - Hold step 4's `registry_lock` from `load_projects` to `save_projects` in
     `create_project` and `update_project`. No `await` inside.
   - Tests: adding or renaming to an id-shaped name is 400.
   - Tests: registering an old name (also a slug-only match) is 409 and leaves
     the file unchanged; a path-only `PUT` that would give an unnamed record
     another's old name is 409; each writer holds `registry_lock` while it
     saves (the fake `save_projects` asserts `registry_lock.locked()`).
   - Tests in the new `apps/web-server/tests/test_project_rename_aliases.py`,
     against a real file (monkeypatch `projects.get_projects_file` to return
     `tmp_path / "projects.json"`, and `projects.is_service_principal` to
     `True` so the temporary paths are accepted): rename adds the old name; rename back restores it
     and lists the other name once; unchanged name adds nothing; an unnamed
     record records its old basename even when the same `PUT` changes `path`;
     409 for a collision with another org's name, alias, slug-only match, and
     a non-id-shaped spelling whose slug is its id (`"<id>!"`), with the file bytes unchanged; after a rename,
     `ingest_spec` with the old name and `no_register=True` creates the task
     under the same project (capture the `project_id` passed to
     `create_spec_ingest_workspace`; a stub that only returns a path proves
     nothing) and the registry still holds one record (setup as in
     `tests/test_specs_ingest_clone.py:66-105`).
   → verify by `python -m pytest apps/web-server/tests/test_project_rename_aliases.py`
   Deps: 4
   Traps: `ProjectCreate` requires `path` on `PUT`; never log or print a
   project record or response (admin responses carry git tokens).
   Skills: none

2. `routes/execution.py`: task status accepts an alias.
   - `_project_key` (lines 111-116) becomes
     `return resolve_project_id(ref, load_projects()) or ref`, importing
     `resolve_project_id` from `.project_authz` (lines 23-27). One intended
     change: a name two projects share now resolves to no project instead of
     the first.
   - The status route must use one resolution. Today `_status_access`
     authorizes the resolved id (line 167) and the handler resolves the
     caller's reference again after an `await` (lines 194 and 147), and asks
     `is_running` with the caller's spelling (line 234).
     - Move the path construction at lines 145-151 into
       `_status_file(project_id: str, spec_id: str) -> Path` (both parts through
       `safe_component`, no registry lookup); `_ingest_path` calls it with
       `_project_key(project_id)`.
     - In the `:` branch of `_status_access` (lines 165-167) also set
       `request.state.ingest_task_id = task_id` (now `<id>:<spec>`) and
       `request.state.ingest_path = _status_file(<id>, spec_id)`. The handler
       already reads `ingest_path`, and a missing file there gives `{}`.
     - In `get_task_status`, call
       `is_running(getattr(getattr(request, "state", None), "ingest_task_id", task_id))`.
       The response keeps the caller's `task_id`. Bare ids are unchanged.
   - Tests in `apps/web-server/tests/test_task_status_ingest.py`, following
     lines 131-148 (`TestClient`, patched `require_task_access` and
     `load_projects`): `<old name>:<spec>` reads the workspace of, and is
     authorized as, the project that lists the alias; a shared name returns
     neither project's status; when the fake access check removes the
     authorized id from the registry and gives another project that id as an
     alias, the response still comes from the authorized workspace; with only
     the in-process registry running `<id>:<spec>` (no `status.json`), the old
     name reports `is_running` true.
   → verify by `python -m pytest apps/web-server/tests/test_task_status_ingest.py`
   Deps: 4
   Traps: the tests patch `ex.load_projects`, so pass `load_projects()`
   explicitly. Open PR #1800 also edits `execution.py`; merge `origin/dev`
   before pushing if it landed (no force push).
   Skills: none

3. `/p/<old slug>` links.
   - `routes/projects.py:349-359` (`project_to_response`): add
     `"aliases": project_data.get("aliases") or []`; assert it in the step 1
     test file.
   - `apps/frontend-web/src/shared/types/project.ts:5-17`: `aliases?: string[]`.
   - `apps/frontend-web/src/lib/project-route.ts`, `findProjectByRef`: keep the
     id, bare-slug chooser and current-slug matches first. Then, if
     `reservations()[normalized]` holds a project id, return only that project
     (or `undefined`), as the fallback does today: an issued slug never passes
     to another project. Otherwise return the project with an alias where
     `slugify(alias, '') === normalized`, only when exactly one project has
     one. `App.tsx:193-197` then redirects to the current slug; no change
     there.
   - Refusal (spec 2a.1 and 2a.2), in the same file:
     - after the id match, a UUID-shaped `ref` returns `undefined`;
     - `projectsForBareSlug` also lists projects with an alias of that slug;
     - `projectSlugs`: a base slug that another project lists as an alias, and
       that has no reservation yet, is stored as `null` (as a duplicate is), so
       `App.tsx:135` cannot reserve it just by loading the list;
     - `isBareSlugChooser`: true when two or more projects have the ref as
       their **current** slug. Otherwise false when the reservation is a project
       id (an alias never overrides it); with no id recorded, true when
       `projectsForBareSlug` has two or more, or has one and the reservation is
       `null`. So a browser whose storage cannot be written still refuses;
     - `projectSlugs` never hands out a generated or base slug that is
       UUID-shaped or that another project lists as an alias: it moves on to the
       next suffix, so every issued link opens its own project;
     - `findProjectByRef` calls `projectSlugs` before `isBareSlugChooser`.
   - `lib/__tests__/project-route.test.ts`: the old slug finds the project with
     empty `localStorage`; two projects sharing the alias give `undefined` with
     empty `localStorage`; one project's alias that is another's current slug
     opens neither with empty `localStorage`, also after `projectSlugs` ran
     first, and the chooser lists both; with the slug reserved for A before B
     appears, it opens A, and nothing once A is gone; a removed UUID listed as
     an alias opens nothing; with A's alias equal to `demo-<B id>` (B's
     generated slug) that link still opens A after `projectSlugs` ran; a project
     named like a removed UUID gets a suffixed slug that opens it, and the bare
     UUID opens nothing; with `localStorage.setItem` throwing, A's alias equal
     to B's current slug opens neither and the chooser lists both.
   → verify by `npx vitest run src/lib/__tests__/project-route.test.ts` in
   `apps/frontend-web`
   Deps: 1
   Traps: the worktree has no `node_modules`; run `npm ci` at the repo root
   (workspaces). The frontend passes `/projects` items through unmapped.
   Skills: none

4. Refuse instead of guessing (spec 2a.1, 2a.3, 2a.4).
   - `routes/project_authz.py:313-325`: add `is_id_shaped(ref)` (full match of
     a UUID, any case) and `project_matches(ref, projects) -> list[str]`: `[ref]`
     if registered; `[]` if id-shaped; else every id whose name or alias is
     `ref`. `resolve_project_id` returns the single match or `None`.
   - `routes/projects.py`: add `registry_lock` (a module `threading.Lock`).
   - `routes/specs.py`: at lines 452-453, raise 404 "Project not found" when
     `project_matches` returns more than one, before the role check, clone,
     registration or workspace. In `_clone_and_register_project` (lines
     260-297), after the clone and under `registry_lock`: raise 400 for an
     id-shaped name; if the name's slug is any project's alias slug, take the
     first `<name>-2`, `-3`, ... that no id, name or alias uses; store no alias
     that is id-shaped or whose slug is any project's alias slug.
   - `routes/tfactory_tasks.py` (lines 143-151, 356-366, 735-752): pass the
     whole registry to `resolve_project_id`; keep the `not in visible` 404, so
     ambiguous, hidden and unknown answer the same.
   - Tests in `test_project_rename_aliases.py`:
     - ingest of a fork whose repository name is another project's old name
       registers `<name>-2`, holds `registry_lock` while saving, and the old
       name still resolves to the original project;
     - ingest with a sender spelling that differs from another project's old
       name but has its slug (`Owner Repo` for `owner-repo`) saves no alias;
     - A is absent before the request and B lists A's UUID as an alias: the
       resolver gives nothing, `<A>:<spec>` status returns nothing of B's, and
       ingest with `no_register=True` is 404;
     - ingest of an unknown UUID with a clone URL stores no alias;
     - self-registration with an id-shaped name gives 400;
     - A has the old name as alias, B has it as name, only B visible, the same
       spec id in both: the list, a task route and the log websocket refuse
       exactly as for an unknown name;
     - ingest of that shared name with a clone URL and registration enabled is
       404, with clone, save and workspace creation never called.
   → verify by `python -m pytest apps/web-server/tests/test_project_rename_aliases.py tests/test_specs_ingest_clone.py tests/test_mcp_stdio_authz.py`
   Deps: none
   Traps: keep the `q_pid not in visible` behaviour for ids; existing tests use
   non-UUID aliases.
   Skills: none

5. Diff review fixes (spec, "Decided during the diff review").
   - `apps/backend/agents/tools_pkg/tools/task_control.py` `project_create`:
     refuse an old name as id or name, and a name containing an id.
   - `routes/specs.py`: an id-shaped unknown ref is 404 before the clone when
     its path is registered. `routes/execution.py`: refuse `a:b:c` unless `a`
     is an id.
   → verify by `python -m pytest tests/test_mcp_project_create.py apps/web-server/tests/test_project_rename_aliases.py apps/web-server/tests/test_task_status_ingest.py`
   Deps: 1, 2, 4

6. New project ids are UUIDs (spec 2c).
   - `task_control.py` `project_create`: after the "already registered" check,
     refuse an id that is not a lowercase hyphenated UUID; the message says to
     pass the AIFactory project id and label it in `name`. Update the tool
     description and this repository's docs; not the handover skills.
   - Fixtures that register a new project use UUID ids.
   - Agent campaign runs (2026-11-18) registered projects with readable ids
     such as `l3-factory-lab-go-build`. Those records keep working; new ones
     like them are refused.
   → verify by `python -m pytest tests/test_mcp_project_create.py tests/test_tfactory_mcp_tools.py tests/test_handover_worktree.py`
   Deps: 5

## Post-merge

1. Wait for a release containing steps 1-4 to be deployed, and get a separate
   owner OK for the production rename. The owner says who types the commands.
2. Runbook. Target: deployment `tfactory`, namespace `factory`; registry
   `/home/nonroot/.tfactory/projects.json` on PVC `tfactory-data`. Every
   command runs in the pod with `kubectl exec`, calling `127.0.0.1:3103` with
   the pod's `APP_API_TOKEN`, so no token leaves it. Print only the HTTP status
   and the fields `id`, `name`, `slug`, `aliases`, `path` and the repository
   basename of `clonedFrom`; never a whole response or record. Any unexpected
   status (403, 404, 409) means stop.
   1. Pre-check from the registry file, not a filtered API list: exactly one
      record is named `olafkfreund-aifactory-demo`; its repository basename is
      `aifactory-demo`; its `path` exists; no other record uses
      `aifactory-demo` as id, name, alias or slug; no other record uses the old
      name. An unreadable file or zero matches means stop, not "nothing to
      rename". Record the task count of
      `GET /api/tfactory/tasks?project_id=olafkfreund-aifactory-demo`. Report,
      but do not rename, other records whose name differs from their
      repository.
   2. Quiet window: no AIFactory build about to hand over, nothing being
      registered or saved.
   3. Backup to `projects.json.pre-1660` on the same PVC, mode 600, confirmed
      identical with `cmp`. It stays in the pod (it can hold tokens). The
      pre-check ran before the quiet window, so repeat all of it against the
      backup and take the task count again; use these values from here on.
   4. Run `cmp` again, then `PUT /api/projects/{id}` with
      `{"name": "aifactory-demo", "path": <stored path>}`.
   5. Verify:
      - the registry record stores name `aifactory-demo` and lists the old name
        in `aliases`; `GET /api/projects` shows name and slug `aifactory-demo`
        (the slug is derived, not stored);
      - `GET /api/tfactory/tasks?project_id=olafkfreund-aifactory-demo` returns
        the same task count as before;
      - in a new private window, `/p/olafkfreund-aifactory-demo` first and then
        `/p/aifactory-demo` both open this project (check the project shown;
        the old link redirects to the new one);
      - compared with the backup, the only differences are `name`, `aliases`
        and `updated_at` of the intended id (print record ids and field names,
        not values).
3. Roll back if needed (see Rollback). Remove the backup when the owner is
   satisfied.
4. Update #1660: tick TF-6 citing `/api/health` 0.14.14 or later; tick TF-3
   only after the O1 and O2 checks, citing their output. The PR says
   `Refs #1660`, not `Closes`, and stops before merge for the owner.

## Tests

From the worktree root, each pytest run with a temporary `HOME`; the shared
venv has no xdist, so run independent files or suites as parallel processes.

```bash
V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv
run() { env -u PYTHONPATH HOME=$(mktemp -d) GRAPHITI_ENABLED=false APP_DISABLE_AUTH=true $V/bin/python -m pytest "$@"; }
run apps/web-server/tests/test_project_rename_aliases.py apps/web-server/tests/test_task_status_ingest.py apps/web-server/tests/test_projects_response_labels.py tests/test_project_org_stamp.py tests/test_specs_ingest_clone.py -q
run apps/web-server/tests/ -m "not slow" -q
run tests/ -m "not slow" -q
$V/bin/ruff format --check apps/backend apps/web-server scripts tests
env -u PYTHONPATH $V/bin/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
(cd apps/frontend-web && npx vitest run && npm run typecheck && npm run lint)
```

All pass. Baseline on `de313ece`: `test_task_status_ingest.py`,
`test_projects_response_labels.py`, `test_specs_ingest_clone.py` and
`test_project_org_stamp.py` give 68 passed.

Also run `graphify update .` if the worktree has a graph. Pre-commit may fail
only on `test_mcp_remote_session_key` (stale local `mcp` package); only then
use `--no-verify` and record it under Deviations.

## Rollback

- Code: revert the PR. Added `aliases` are ignored or honoured harmlessly by the
  older code. If the production rename already ran, undo it first: the older
  code would not resolve the old name in task status or `/p/` links.
- Production rename: the same `PUT` with the old name. Copy the backup over the
  file only if the file is damaged, since that drops later writes.

## Deviations

- The second review-fix commit and the step 6 commit used `--no-verify`: the pre-commit test lane
  stopped only on `test_mcp_remote_session_key` (stale local `mcp` package).
- Step 4: `tests/test_tfactory_tasks_scope.py` (#1661) asserted that a name
  shared with a hidden project resolved to the visible one. Spec 2a.3 reverses
  that, so its three tests now expect a refusal or use an unshared name; the
  consequence is added to the spec's Risks.

- Diff review round 1: the step 1 test that expected 409 for `"<id>!"` is
  dropped, since such a name is now refused with 400.
- Diff review round 2: a rename keeps an old name that merely contains an id
  (round 1 dropped it); step 5 added.
- Diff review round 1: new names and sender aliases that contain an id are
  refused (not only id-shaped ones); ingest drops a sender alias matching any current name;
  the chooser ignores UUID refs; slug reservations have no prototype.

## Evidence

- Local runs with a temporary `HOME`: `apps/web-server/tests` 611 passed, 1
  xfailed. `tests/` (all files but `test_mcp_remote_session_key.py`, stale local
  `mcp`) in 8 processes: all pass except `test_multi_arch_buildable` (no
  registry token here) and one rmux test that fails only when `HOME` is under
  `/tmp` (19/19 pass outside it).
- Frontend: vitest 547 passed, typecheck clean, lint 0 errors. The new link
  tests fail without the change (6 of 13).
- `ruff format --check`, `ruff check apps/backend tests scripts` and the ratchet
  against `origin/dev` pass.

## Review triage

- codex r1: 5 findings
- codex r1 F1 [blocker] task status authorizes and reads through two separate resolutions => fixed (step 2 carries the authorized id to the read, with a test)
- codex r1 F2 [blocker] an alias ahead of the reservation can redirect an issued link => fixed (step 3 puts the reservation first; ambiguity need not end the lookup, because only an issued owner can then resolve)
- codex r1 F3 [blocker] the runbook pre-check and backup can see different registries => fixed (Post-merge 2.3 repeats the pre-check on the backup; 2.5 limits the diff to name, aliases, updated_at)
- codex r1 F4 [blocker] the private-window acceptance condition was missing => fixed (O1, O2 and Post-merge 2.5)
- codex r1 F5 test fixtures imprecise (projects file path, ingest target) => fixed (step 1)
- codex r2: 2 findings
- codex r2 F1 [blocker] the read path is resolved again after authorization, so a removed id could match another project's alias => fixed (step 2 builds the path from the authorized id, no second lookup; not re-reviewed, 2-round limit)
- codex r2 F2 [blocker] in-process status is keyed by the caller's spelling => fixed (step 2 asks is_running with the authorized id; not re-reviewed, 2-round limit)
- codex r3: 4 findings (NOT READY; both r2 fixes confirmed; owner approved the spec amendment)
- codex r3 F1 [blocker] a reference that is an id no longer registered is still tried as a name or alias => fixed (spec 2a.1, step 4)
- codex r3 F2 [blocker] a `/p/` link that is one project's old name and another's current slug resolves instead of returning nothing => fixed (spec 2a.2, step 3)
- codex r3 F3 [blocker] some task routes narrow the registry before resolving a reference, so an ambiguous one can look unique => fixed (spec 2a.3, step 4)
- codex r3 F4 [blocker] spec ingest does not stop on an ambiguous reference before its registration fallback => fixed (spec 2a.4, step 4)
- codex r4: 5 findings (NOT READY; the plan stays draft pending an owner decision on F1)
- codex r4 F1 [blocker] the browser only sees the visible projects, so it cannot tell that an old link is contested => fixed (owner chose never to issue an old name again: spec 2b; existing clashes accepted)
- codex r4 F2 [blocker] the chooser would override an existing reservation => refuted: the chooser rule counts only projects that currently share the slug; wording made explicit (step 3)
- codex r4 F3 [blocker] a generated link can equal another project's old name => fixed (step 3)
- codex r4 F4 [blocker] an existing id-shaped name can give a link the new reader refuses => fixed (step 3)
- codex r4 F5 the release named for the production rename omits step 4 => fixed (Post-merge 1)
- codex r5: 4 findings (NOT READY; all small, no design choice)
- codex r5 F1 [blocker] the contest is lost when browser storage cannot be written => fixed (step 3)
- codex r5 F2 [blocker] step 4 needs a lock and tests that step 1 owns => fixed (lock moved to step 4, assertions to step 1)
- codex r5 F3 [blocker] one test expects two different statuses => fixed (step 1)
- codex r5 F4 [blocker] no assertion that a conflicting sender alias is dropped => fixed (step 4)
- codex r6: 0 findings (confirmation of r5; READY)
- codex diff r1: 4 findings (NOT READY)
- codex diff r1 F1 [blocker] a built link can equal the old name of a project the browser cannot see => fixed (names containing an id are refused)
- codex diff r1 F2 [blocker] ingest can store a sender alias matching another project's current name => fixed
- codex diff r1 F3 a removed id can still show a chooser => fixed
- codex diff r1 F4 an old name equal to an object property name is not followed => fixed
- codex diff r2: 4 findings (NOT READY; round 1 F2-F4 confirmed fixed)
- codex diff r2 F1 [blocker] a built link can still equal the old name of an unseen project => partly fixed (the old name is kept); the rest needs an existing name holding another project's id, deferred: a clash already in the data
- codex diff r2 F2 [blocker] an unknown id with a clone URL can reuse a registered project => fixed (step 5)
- codex diff r2 F3 [blocker] the local MCP registration ignores old names => fixed (step 5)
- codex diff r2 F4 [blocker] a status reference with two separators can read two ways => fixed (step 5)
- codex diff r3: 2 findings (NOT READY at 4a22814c; round 2 F2-F4 confirmed; the two-round limit is reached)
- codex diff r3 F1 [blocker] for a project whose id is not a UUID, a built link can match another project's old name => open, confirmed by reading
- codex diff r3 F2 [blocker] a removed id that is not a UUID can be taken as a name later => open, confirmed by reading
- codex diff r3 F1 and F2 => fixed for new records (step 6, manager decision); existing non-UUID ids are a listed limit
- codex diff r4: 0 findings (step 6 and spec 2c only; READY at d4fa1bc3)

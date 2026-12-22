---
status: approved
issue: 1660
intent: intent/2026-12-22-1660-legacy-project-names.md
---

# Spec: rename a legacy project and keep its old name working

## Design

A rename through `PUT /api/projects/{id}` keeps the old name as an alias, and
every lookup that accepts a name today also accepts an alias. The production
record is then renamed once, by hand, with that endpoint. No new route, field
type or migration code: project records already carry `aliases`
(`routes/specs.py:283-286`), and `resolve_project_id` already reads it
(`routes/project_authz.py:313-325`).

Paths below are under `apps/web-server/server/` unless they start with `apps/`.

### 1. Rename keeps the old name (`routes/projects.py:793-836`)

When `name` is given and differs from the current name (the stored name, or the
path basename if none is stored):

- Refuse with 409 if the new name's slug equals the slug of another project's
  id, name or alias, in any org. That project would otherwise make both
  references ambiguous (`resolve_project_id` returns nothing for two matches).
  The message names no other project.
- Append the current name to `aliases`, without duplicates, and drop the new
  name from the list, so renaming back works.

A `PUT` that keeps the name behaves as today. The slug expression at
`routes/projects.py:340-348` moves into a small function used by both the
response and this check.

### 2. Lookups honour aliases

Already alias-aware through `resolve_project_id`: spec ingest
(`routes/specs.py:453`), the spec-task list and websocket
(`routes/tfactory_tasks.py:145,362,738`), handback (`routes/handback.py:237`)
and the MCP router (`mcp_stdio/router.py:331-332`). Two lookups are not:

- `routes/execution.py:111-116` `_project_key` matches `name` only. It becomes
  `resolve_project_id(ref, load_projects()) or ref`. One change in behaviour: a
  name that two projects share now resolves to nothing instead of the first one.
- `/p/<slug>` links. `project_to_response` (`routes/projects.py:349-359`) adds
  `aliases`; `Project` (`apps/frontend-web/src/shared/types/project.ts:5-17`)
  gets `aliases?: string[]`; `findProjectByRef`
  (`apps/frontend-web/src/lib/project-route.ts:72-80`) matches, after current
  slugs, an alias whose slug equals the link, only when exactly one project has
  it. The browser-local reservation there covers only browsers that saw the old
  slug.

Task routes that take only `<project id>:<spec>` (`resolve_task_project`,
`routes/project_authz.py:328-344`) do not accept a current name either, and stay
as they are.

### 2a. Refuse instead of guessing (amendment, owner decision 2026-12-22)

These four rules override anything above that reads otherwise.

1. **Ids are only ids.** A reference shaped like a project id (a UUID) matches
   a registered id or nothing, never a name or alias. Registration and rename
   refuse an id-shaped name (400). Spec ingest does not store an id-shaped
   alias. Existing id-shaped names and aliases stay stored but no longer
   resolve; the project is still reached by its id.
2. **An old `/p/` link that fits two projects opens neither** (one project's old
   name and another's current or old name), unless this browser already
   reserved the slug for one of them. Loading the project list must not create
   that reservation for a contested slug.
3. **Resolve first, check visibility after.** A name is resolved against the
   whole registry, so a shared name is refused even when the caller sees only
   one of the projects. The refusal is the answer for an unknown project.
4. **Spec ingest refuses an ambiguous reference** before any clone,
   registration or workspace, also with registration enabled, with the answer
   for an unknown project.

Rules 3 and 4 change `routes/tfactory_tasks.py` and `routes/specs.py`, which
section 2 listed as needing no change.

Decided during the diff review under the owner's instruction of 2026-12-22 to
take the safest option (relayed to the implementing session; not recorded on
#1660):

- A new name that **contains** an id is refused too, at rename, registration
  and ingest, and ingest stores no sender alias containing one. Otherwise an old
  name could equal the `<name>-<id>` link the browser builds for another, unseen
  project. A rename still keeps an existing old name that contains an id, so a
  browser that sees the project knows that link is taken. For a project the
  browser cannot see, such a name is a clash already in the data.
- An unknown id never reuses the project registered at the clone path: ingest
  answers as for an unknown project, before the clone.
- The local MCP `project_create` refuses an old name as id or name, and a name
  containing an id.
- Task status refuses a reference that can be split two ways (`a:b:c` where `a`
  is not a project id).
- Ingest stores no sender alias whose slug is any project's id, current name or
  old name.

### 2c. A new project id is a UUID (amendment, manager decision 2026-12-22)

Decided by the manager session under the owner's message of 2026-12-22
("I preapprove all your recommendations just do it"), relayed to the
implementing session.

- The local MCP `project_create` accepts a **new** id only as a lowercase
  hyphenated UUID, the form the portal writes; the refusal says to pass the
  AIFactory project id and put the readable label in the name.
- Existing non-UUID ids keep working, and registering one again answers
  "already registered" as before.
- Accepted limit: for an existing non-UUID id, the built `/p/` link can match
  another project's old name, and once removed that id can be taken as a name.
  The pre-deploy check lists them.

### 2b. An old name is never issued again (amendment, owner decision 2026-12-22)

- Registration and rename refuse (409) a name whose slug is that of another
  project's alias. The message says only that the name is taken.
- Automatic registration during ingest takes a suffixed name (`<repo>-2`, ...)
  instead of refusing, so fork handovers keep working. It stores no sender
  alias that is another project's alias.
- The check and the write happen under one registry lock.

Accepted limits: clashes that already exist in the data (including two projects
that already share a name when one is renamed), and reuse of a removed
project's old name. Under them, a browser that sees only one of two clashing
projects can open that one from the old link.

### 3. Production rename (runbook, owner action, not part of the PR)

Runs only after a release with sections 1 and 2 is deployed, and only with a
separate owner OK. Target: deployment `tfactory`, namespace `factory`; the
registry is `/home/nonroot/.tfactory/projects.json` on PVC `tfactory-data`
(factory-gitops `apps/tfactory/manifests/manifests.yaml`). Every command runs in
the pod with `kubectl exec`, calling `127.0.0.1:3103` with the pod's
`APP_API_TOKEN`, so no token leaves it. Output is limited to the HTTP status and
the fields `id`, `name`, `slug`, `aliases`, `path` and the repository basename
of `clonedFrom`; never a whole response or record (they can hold git tokens).

1. **Pre-check, from the registry file**, not from a filtered API list. Exactly
   one record is named `olafkfreund-aifactory-demo`; its repository basename is
   `aifactory-demo`; its `path` exists; no other record uses `aifactory-demo` as
   id, name, alias or slug; no other record uses the old name. An unreadable
   file or zero matches means stop, not "nothing to rename". Record the old
   name's task count from `GET /api/tfactory/tasks?project_id=<old name>`. Report,
   but do not rename, any other record whose name differs from its repository.
2. **Quiet window.** No AIFactory build about to hand over and nothing being
   registered or saved: the file is rewritten whole with no lock
   (`services/project_store.py:66-68`).
3. **Backup** on the same PVC: `projects.json.pre-1660`, mode 600, confirmed
   identical with `cmp`. It stays in the pod because it can hold tokens.
4. **Rename:** run `cmp` again, then
   `PUT /api/projects/{id}` with `{"name": "aifactory-demo", "path": <stored path>}`.
   `path` is required by the request model (`routes/projects.py:136-146`).
5. **Verify:** the checks under O1 and O2, and a comparison with the backup that
   shows only that record changed.
6. **Roll back** with the same `PUT` and the old name. Copy the backup over the
   file only if the file is damaged, since that drops later writes.
7. Remove the backup when the owner is satisfied, then update #1660 (O3).

Who types the commands (the owner or the manager session) is the owner's choice
when giving the OK; the steps are the same.

## Alternatives rejected

- **Edit `projects.json` by hand.** No authorization, no collision check, and the
  next rename is still unsafe.
- **Rename automatically at startup.** Changes every old record unattended; the
  owner wants to approve the production rename.
- **Change AIFactory to hand over the repository name.** Another repo and
  release, and old links and references would still break.
- **Make `path` optional on `PUT`.** A second request model for one manual call;
  sending the stored path does the job.
- **Rely on the browser's slug reservations for old links.** They exist only in
  browsers that saw the old slug.
- **Move TF-3 to Factory#3857 phase 3.** The intent chose to fix it now; a
  single id across portals stays there.

## Risks

- **Production data (`factory`/`tfactory`).** A bad write loses registrations.
  Covered by the backup, the quiet window and the comparison. The quiet window is
  procedure only; there is no lock, as today.
- **Clashes and removed names** (section 2b): a new registration or rename
  cannot take another project's old name. It can still take another project's
  current name, which is refused as shared everywhere (section 2a). Clashes
  already in the data and reuse of a removed project's old name are accepted.
- **A shared name is refused for everyone, across orgs** (section 2a.3). A
  project registered anywhere under the same name makes references by that name
  fail, including AIFactory handovers; references by id still work. This
  replaces the earlier rule that resolved a name within the caller's visible
  projects.
- **A refused spec ingest differs from an unknown one that would have
  registered**, so a caller who may register can tell a name is shared. No id
  or owner is revealed.
- **A sender that identifies an unregistered project by its own UUID** gets no
  alias, so a later call without a clone URL is not found. AIFactory sends a
  name.
- **409 reveals that a name is taken**, possibly in another org, to a project
  admin. Accepted: it reveals no id or owner.
- **The `db` project backend** is not covered: these routes already refuse it
  (`routes/projects.py:235-251`), and `services/project_migration.py:131-141`
  copies only name and path, so aliases would be lost along with the other
  extras. Production uses the JSON file.

## Verification

- O1: after the runbook, the registry and `GET /api/projects` show name and slug
  `aifactory-demo`, and `/p/aifactory-demo` opens the project. Post-merge.
- O2: before merge, tests show that
  - a rename adds the old name to `aliases`, a rename back restores it, and an
    unchanged name adds nothing;
  - a colliding name, alias or slug gives 409 and leaves the file unchanged;
  - after a rename, spec ingest with the old name reuses the project without
    registering another, and `<old name>:<spec>` status resolves;
  - `findProjectByRef` finds the project by its old slug with empty
    `localStorage`, and returns nothing when two projects share the alias
    (`apps/frontend-web/src/lib/__tests__/project-route.test.ts`).

  After the runbook: `GET /api/tfactory/tasks?project_id=olafkfreund-aifactory-demo`
  returns the same task count as before, and both `/p/` links open the project in
  a private window.
- O3: the TF-6 box is ticked citing `/api/health` 0.14.14 or later; the TF-3 box
  is ticked only after the O1 and O2 post-merge checks, citing their output. The
  PR says `Refs #1660`, not `Closes`.

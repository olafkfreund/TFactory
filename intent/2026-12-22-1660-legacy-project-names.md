---
status: approved
issue: 1660
author: olafkfreund
---

# Intent: a project registered before #1661 carries the same name here as in the other portals

## Problem

Issue #1660 has two unticked findings. Checked against `origin/dev` at
`f0a82f32` on 2026-12-22:

- **TF-6 (welcome copy) is fixed.** #1745 and #1759 are in v0.14.14, and
  production `/api/health` reports 0.14.14. Only the box is unticked.
- **TF-3 (project names differ per portal) is fixed only for projects
  registered since #1661.** Those are named by the repository
  (`routes/projects.py:749-750`, `routes/specs.py:523`). An older record keeps
  the stored `olafkfreund-aifactory-demo`, while AIFactory and PFactory show
  `aifactory-demo`. The slug comes from the name, so `/p/aifactory-demo` does
  not match it. The owner saw this on production on 2026-12-02. The
  production project list was not read for this intent.

Renaming the record alone is not safe. AIFactory hands work over with its
workspace directory name, `olafkfreund-aifactory-demo`
(AIFactory `pfactory/tfactory_client.py:216-227,787`), which TFactory resolves
by name or alias (`routes/project_authz.py:313-325`). A rename through
`PUT /api/projects/{id}` keeps no alias (`routes/projects.py:828-836`).

## Proposed outcome

- **O1.** On production TFactory the affected project's name and slug are the
  repository name.
- **O2.** A handover or task reference that uses the old name still reaches the
  same project.
- **O3.** The TF-3 and TF-6 boxes in #1660 match what was observed.

## Affected users and systems

TFactory's project registry on production (stored names), AIFactory's handover
to TFactory, and `/p/<slug>` links into TFactory.

## Constraints

Raised by the Codex review of an earlier data-only draft, and checked in the
code. The spec must cover them.

- Editing production records is a data migration, so the task is heavy. The
  registry is one JSON file rewritten whole (`services/project_store.py:66-68`):
  keep a copy before the change and make it while nothing is registering.
- `PUT` and `GET /api/projects` return stored git tokens to an admin
  (`routes/projects.py:301`): never print a response body.
- `execution._project_key` (`routes/execution.py:111-116`) matches the name
  only, not aliases.
- Do not rename onto a name, alias or slug another project already uses.
- A failed or filtered project list must not count as "nothing to rename".
- "Same id in all four portals" stays with Factory#3857 phase 3.

## Open questions

1. Fix it now, or move TF-3 to Factory#3857 phase 3 (no issue exists for that
   phase yet) and leave the record as it is? Recommended: now. It is a small
   change (keep the old name as an alias on rename, then rename), and the
   mismatch breaks the project link between portals.
2. Who runs the production rename: you, or the manager session with an admin
   token you supply?

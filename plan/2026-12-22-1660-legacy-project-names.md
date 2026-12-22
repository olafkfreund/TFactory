---
status: draft
issue: 1660
tiers:
  1: "light — read-only listing of the projects"
  2: "standard — edits a few stored production records through the existing admin endpoint; reversible with the same call and checked by reading them back"
  3: "light — ticks two boxes in the issue"
reviewers:
  - codex (plan) # default plan reviewer; checks the no-code claim against the code. No diff review: no code changes
files:
  - plan/2026-12-22-1660-legacy-project-names.md
dependencies: []
---

# Plan: TFactory issue 1660, the two open UI findings

## Why

Issue #1660 has two unticked findings. Checked against `origin/dev` at
`f0a82f32` on 2026-12-22:

- **TF-6 (welcome copy) is fixed.** #1745 and #1759, both in v0.14.14.
  `locales/en/welcome.json:4` reads "Generate, run and triage tests for your
  changes with AI agents". Only the box in the issue is unticked.
- **TF-3 (project names differ per portal) is fixed for new registrations
  only.** #1661 (v0.14.1) names a clone by the repository name
  (`routes/projects.py:749-750`, `routes/specs.py:523`). The name is stored,
  so a project registered earlier keeps `olafkfreund-aifactory-demo`. The
  owner saw that on production on 2026-12-02. Production was not read for
  this plan.

## Proposed outcome

- **O1.** On production TFactory, those projects have the repository name as
  their name and, unless another project already has it, as their slug.
- **O2.** The TF-3 and TF-6 boxes in #1660 match what was observed.

## Design

No code. Rename the old records with the endpoint that already exists,
`PUT /api/projects/{id}` (`routes/projects.py:793-836`, project admin). Its
body model requires `path` or `git_url`; the handler ignores `git_url`, so
send it next to `name` and the stored path stays as it is. Checked locally on
2026-12-22 by calling `update_project` with a stubbed store: name and slug
became `aifactory-demo`, path unchanged.

Rejected:

- Deriving the name when the record is read: the stored name is also a lookup
  key (`project_authz.resolve_project_id`, `execution._project_key`), so the
  UI and the API would disagree.
- A startup migration that renames and keeps the old name in `aliases`: a
  heavy task and new code for a handful of records.
- Waiting for the shared registry (Factory#3857 phase 3): no issue exists for
  that phase yet. It still owns "same id in all portals"; this plan only
  aligns names and slugs.

Risks:

- A caller that names a project `olafkfreund-aifactory-demo` without a
  `git_url` gets 404 afterwards. Ids and stored aliases keep working.
- An old `/p/olafkfreund-aifactory-demo` link keeps working only in a browser
  that already opened it (`project-route.ts`, `findProjectByRef`).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 old records carry the repository name | `GET /api/projects` after step 2 | pre-merge |
| O2 issue boxes match | `gh issue view 1660` after step 3 | pre-merge |

## Steps

The manager runs all three, in order. The owner supplies an admin API token in
`TFACTORY_TOKEN`; never print it. If the production proxy rejects the token,
stop and ask.

1. List the candidates, and keep the output as the rollback record:
   `curl -fsS -H "Authorization: Bearer $TFACTORY_TOKEN" https://tfactory.freundcloud.org.uk/api/projects | jq -r '.[] | [.id, .name, .slug, .repoLabel] | @tsv'`.
   A candidate has a name equal to its `repoLabel` with `/` replaced by `-`.
   Skip one whose repository name is already used by another project, and
   report it. A record with the long name but no `repoLabel`: ask the owner.
   → verify by showing the owner the candidate list (it may be empty).
   Deps: none
   Traps: the list is filtered to what the token may view.
   Skills: none
2. For each candidate, `curl -fsS -X PUT` on `/api/projects/<id>` with
   `-H "Content-Type: application/json"`, the same token header and
   `{"name": "<repo>", "git_url": "https://github.com/<owner>/<repo>"}`.
   → verify by running the step 1 command again: name and slug are `<repo>`.
   Deps: 1
   Traps: production data; only after this plan is approved.
   Skills: none
3. In the body of #1660 tick TF-6, and TF-3 only if step 2 (or an empty list in
   step 1) shows the names match. Leave closing the issue to the owner.
   → verify by `gh issue view 1660 -R olafkfreund/TFactory`.
   Deps: 2
   Traps: none
   Skills: none

## Tests

No code changes. `pytest apps/web-server/tests/test_projects_response_labels.py`
covers the naming of new registrations: 9 passed on 2026-12-22.

## Rollback

Send the same `PUT` with the old name from the step 1 output.

## Deviations

None yet.

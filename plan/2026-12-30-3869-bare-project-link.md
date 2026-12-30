---
status: approved
issue: 3869
tiers:
  1: "standard - local routing logic: which project a link opens, with tests that fail first"
  2: "light - one changelog entry"
reviewers:
  - codex (plan)   # old names (aliases) meet the new rule
  - codex (diff)   # the implementer's blind spots
files:
  - plan/2026-12-30-3869-bare-project-link.md
  - apps/frontend-web/src/lib/project-route.ts
  - apps/frontend-web/src/lib/__tests__/project-route.test.ts
  - CHANGELOG.md
dependencies: []
---

# Plan: a project link opens the same project in every browser (Factory#3869, item 2)

## Why

The server sends a `slug` with each project, but `projectSlugs` puts the
browser's memory (`tfactory-project-slug-reservations`) above it. Remove a
project `Demo`, or one of two with that name: in a browser that saw the old
list, `/p/demo` opens nothing or asks which project is meant. A new browser
opens the remaining project.

## Proposed outcome

These hold for a server slug that is not shaped like a project id (such a
reference only ever names that id, and an exact id wins over a slug).

- **O1.** A server slug held by exactly one project, and not the old name of
  another, opens that project at `/p/<slug>`, whatever the browser remembers.
- **O2.** When that slug is also the old name of another project, every browser
  asks which one is meant.
- **O3.** A `/p/<slug>-<id>` link made while two projects shared a name still
  opens its project in any browser after the other one is removed.

## Design

A project with a server `slug` takes the bare slug from the current list, not
from memory, and `isBareSlugChooser` does not read memory for it either (so a
browser with full storage and a stale entry agrees too). The alias rule stays:
a name that is another project's old name is not given away. A project without
a `slug` (older data, and the existing tests) keeps today's behaviour.

`findProjectByRef` also reads `<base>-<id>` straight from the list, after the
old-name match, so an old name still wins over a made-up form
(`never issues a link that is another project's old name` checks this).

Same rule as AIFactory (AIFactory#2439).

This reverses one #1660 rule for real server data: "an issued link stays with
its project". A browser that opened project A at `/p/demo` will now ask, once A
is renamed and another project is named `demo` (O2). The server always sends a
`slug` (`apps/web-server/server/routes/projects.py`, line 411) and refuses a new name that is
another project's old name, so this is narrow. The test `keeps a reserved link
on its owner` still passes only because its fixtures have no `slug`.

Risk, accepted as in AIFactory: a bookmark `/p/demo` made for a removed project
now opens the new project of that name in every browser.

Left for epic Factory#3857 phase 3 (not here): stored unique slugs from the
shared registry. Until then a browser may still remember the owner of a link
that no project holds as its slug, that is an old name. Two cases differ per
browser: an old name shared by two projects, and an old name held by one
project when the remembered owner has been removed (that browser opens nothing,
a new one opens the holder). Kept on purpose: #1660 does not pass a removed
project's link on through an old name.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 one holder opens at the bare slug | tests `removed twin`, `old collision` and `full storage` | pre-merge |
| O2 an old name clash asks everywhere | test `asks in every browser when another project used the name before` | pre-merge |
| O3 the suffixed link opens in a new browser | test `opens a collision link in a new browser after the twin is removed` | pre-merge |

## Steps

1. Tests first, then the fix.
   - `apps/frontend-web/src/lib/__tests__/project-route.test.ts`: add at the end
     (after line 146). All five tests fail today.

     ```ts
     // #3869: an old browser and a new one open the same project for the same address.
     describe('a unique server slug wins over browser memory (#3869)', () => {
       const A = 'aaaaaaaa-1111-4111-8111-111111111111';
       const B = 'bbbbbbbb-2222-4222-8222-222222222222';
       const demo = (id: string) => project(id, 'Demo', '2026-01-01', 'demo');
       beforeEach(() => localStorage.clear());
       it.each([['removed twin', [demo(A)]], ['old collision', [demo(A), demo(B)]]])('%s', (_label, before) => {
         projectSlugs(before);
         expect(findProjectByRef([demo(B)], 'demo')?.id).toBe(B);
         expect(projectSlug([demo(B)], demo(B))).toBe('demo');
         expect(isBareSlugChooser([demo(B)], 'demo')).toBe(false);
       });
       it('ignores stale memory when the browser has full storage', () => {
         projectSlugs([demo(A), demo(B)]);
         const write = vi.spyOn(localStorage, 'setItem').mockImplementation(() => { throw new Error('full'); });
         try {
           expect(findProjectByRef([demo(B)], 'demo')?.id).toBe(B);
           expect(isBareSlugChooser([demo(B)], 'demo')).toBe(false);
         } finally {
           write.mockRestore();
         }
       });
       it('asks in every browser when another project used the name before', () => {
         projectSlugs([demo(A)]);
         const now = [{ ...project(A, 'Other', '2026-01-01', 'other'), aliases: ['demo'] } as Project, demo(B)];
         expect(findProjectByRef(now, 'demo')).toBeUndefined();
         expect(isBareSlugChooser(now, 'demo')).toBe(true);
       });
       it('opens a collision link in a new browser after the twin is removed', () => {
         expect(findProjectByRef([demo(B)], `demo-${B}`)?.id).toBe(B);
       });
     });
     ```

   - `apps/frontend-web/src/lib/project-route.ts` line 72:
     `else if (!(base in history))` becomes
     `else if (group[0].slug || !(base in history))`, with a one-line comment:
     a server slug is the same in every browser, so it wins over memory (#3869).
   - Same file, in `isBareSlugChooser`, replace line 50 with:

     ```ts
     const holders = projects.filter((project) => baseSlug(project) === slug);
     if (holders.length > 1) return true;
     // A server slug is decided by the list alone, never by memory.
     if (holders[0]?.slug) return projectsForBareSlug(projects, slug).length > 1;
     ```

   - Same file, line 104 (the last line of `findProjectByRef`) becomes:

     ```ts
     if (renamed.length) return renamed.length === 1 ? renamed[0] : undefined;
     return projects.find((project) => `${baseSlug(project)}-${project.id}`.toLowerCase() === normalized);
     ```

   → verify by `npx vitest run src/lib/__tests__/project-route.test.ts` and
   `npm run typecheck` in `apps/frontend-web`. All old tests pass unchanged.
   Deps: none
   Traps: a worktree has no `node_modules`; link them from the main clone for
   the run and remove the links before committing. Do not touch
   `components/factory-ui/` (vendored from the hub).
   Skills: none
2. `CHANGELOG.md`, under `## Unreleased`, a `### Fixed` entry: "A project link
   such as `/p/demo` opens the same project in every browser, also after a
   project with the same name was removed (Factory#3869)."
   Deps: 1
   Traps: none
   Skills: none

## Tests

`cd apps/frontend-web && npx vitest run src/lib/__tests__/project-route.test.ts`
passes; before the fix the five new tests fail.

## Rollback

Revert the commit. The browser memory keeps the same key and shape.

## Deviations

None yet.

## Evidence

## Review triage

- codex-plan r1: 8 findings
- codex-plan r1 F2 [major] the risk section left out that a #1660 rule is reversed for real server data => fixed (draft: stated in Design)
- codex-plan r1 F3 [minor] the "left" sentence missed an old name whose remembered owner was removed => fixed (draft: sentence widened; behaviour kept)
- codex-plan r1 F4 [minor] with full storage, stale memory still showed the chooser => fixed (draft: `isBareSlugChooser` ignores memory for a server slug, test added)
- codex-plan r1 F6 [minor] O1 and O2 too broad: an id-shaped reference never resolves as a slug => fixed (draft: outcomes qualified)
- codex-plan r1 F7 [major] a remembered owner of `demo-<full id>` hides the new fallback => refuted: the server refuses names that hold an id (`projects.py` 254-256, 278, 740)
- codex-plan r1 F8 [minor] test claims hold; AIFactory needs no change => no change; vitest, typecheck and a browser were not run in review
- F1 and F5 concern PFactory and are recorded in its plan

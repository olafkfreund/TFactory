---
status: draft
issue: 1733
spec: spec/2026-12-01-1733-react-router-security-bump.md
coders:
  1: codex # Apply and compare the two-file upstream patch in the existing worktree.
reviewers:
  - claude # Check the pinned patch, test gates and downstream order in the plan.
  - claude # Compare the implemented diff against the plan and upstream patch.
files:
  - intent/2026-12-01-1733-react-router-security-bump.md
  - spec/2026-12-01-1733-react-router-security-bump.md
  - plan/2026-12-01-1733-react-router-security-bump.md
  - apps/frontend-web/package.json
  - package-lock.json
dependencies:
  - apps/frontend-web/package.json
  - package-lock.json
---

# Plan — Publish the exact TFactory React Router security bump

Copy the existing Dependabot update of React Router from 8.3.0 to 8.5.1 onto the owner-authored #1733 branch. Preserve the manifest and workspace lockfile changes exactly. The earlier Dependabot runs failed with a GHCR permission error. Test the owner-authored branch through the existing gates to verify image access and that the lockfile clears the two advisories.

## Steps

1. From the issue worktree, fetch `origin dev` and `refs/pull/1730/head`. Verify the fetched PR head equals `055fc70f65120ee731718413da02c6de823f456e` and the PR patch contains only `apps/frontend-web/package.json` and the root `package-lock.json`. Bring current `origin/dev` into the issue branch before applying the dependency patch. Apply the pinned two-file patch with `git apply --check` followed by `git apply`. Stop if the patch conflicts or the pinned change cannot be verified. Compare the implementation diff against the upstream patch before committing. Do not regenerate the lockfile.
2. Run the local tests below and publish the previously authorized owner-authored PR against `dev`. Use `Closes #1733` and link the three artifacts and upstream PR. Require all normal checks on the current PR head, including `docker (P0 acceptance)`. Confirm the lockfile scan clears CVE-2026-139995 and CVE-2026-139996, then merge through the ordinary protected workflow. A failed pull from GHCR or failed scan blocks the merge.
3. Bring updated `dev` into [TFactory auth PR #1732](https://github.com/olafkfreund/TFactory/pull/1732) and require fresh green CI before merging it. Fetch the resulting published TFactory source and verify compatibility before landing [Factory auth PR #3975](https://github.com/olafkfreund/Factory/pull/3975).

## Tests

- `git diff --check` and compare the implementation diff with the pinned Dependabot change. Verify the React Router manifest asks for `^8.5.1` and the lock resolves `8.5.1`.
- Use the Node version from `.nvmrc`. Run root `npm ci --include=dev`, then `npm -w apps/frontend-web run typecheck`, `npm -w apps/frontend-web run test` and `npm -w apps/frontend-web run build`.
- Confirm the frontend jobs and Docker acceptance are green on the actual owner-authored head. Review the scan output on that run for both advisory IDs.

## Rollback

Before merge, close or revise the dependency PR on any failing gate. If the merged dependency causes a regression, revert its PR through normal CI. A revert restores the vulnerable dependency, so keep the auth publication on hold until a patched version passes.

## Deviations

None yet.

---
status: approved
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

Copy the existing Dependabot update of React Router from 8.3.0 to 8.5.1 onto the owner-authored #1733 branch. Preserve the manifest and workspace lockfile changes exactly, including the lockfile version metadata sync to 0.14.9, the hoisted Router entry and the transitive `@remix-run/route-pattern` entry. The earlier Dependabot runs failed with a GHCR permission error. Test the owner-authored branch through the existing gates to verify image access and that the lockfile clears the two advisories.

## Steps

1. The manager fetches `origin dev` and `refs/pull/1730/head`. Verify the fetched PR head equals `055fc70f65120ee731718413da02c6de823f456e` and the PR patch contains only `apps/frontend-web/package.json` and the root `package-lock.json`. The manager brings current `origin/dev` into the issue branch. Apply the pinned two-file patch with `git apply --check` followed by `git apply`. Stop if the patch conflicts or the pinned change cannot be verified. Compare the implementation diff against the upstream patch and report the result. The manager verifies the comparison and commits. Do not regenerate the lockfile.
2. Run the local tests below and publish the previously authorized owner-authored PR against `dev`. Use `Closes #1733` and link the three artifacts and upstream PR. Require all normal checks on the current PR head, including the GHCR-dependent `backend (ruff + pytest)`, `Build root Dockerfile` and `docker (P0 acceptance)` jobs. Verify that `test_frontend_lockfile_no_high_critical` passed on that exact head, then merge through the ordinary protected workflow. A failed pull from GHCR or failed scan blocks the merge.
3. Bring updated `dev` into [TFactory auth PR #1732](https://github.com/olafkfreund/TFactory/pull/1732) and verify fresh green CI. Hand off to the auth task at that point. [Factory auth PR #3975](https://github.com/olafkfreund/Factory/pull/3975) waits for compatible published TFactory source.

## Tests

- `git diff --check` and compare the implementation diff with the pinned Dependabot change. Verify the React Router manifest asks for `^8.5.1` and the lock resolves `8.5.1`.
- Use the Node version from `.nvmrc`. Run root `npm ci --include=dev`, then `npm -w apps/frontend-web run typecheck`, `npm -w apps/frontend-web run test` and `npm -w apps/frontend-web run build`.
- Confirm the frontend jobs and Docker acceptance are green on the actual owner-authored head. Check that `test_frontend_lockfile_no_high_critical` reports `PASSED`. This test reported CVE-2026-139995 and CVE-2026-139996 on the auth PR and lists advisory IDs only when the test fails.

## Rollback

Before merge, close or revise the dependency PR on any failing gate. If the merged dependency causes a regression, revert its PR through normal CI. A revert restores the vulnerable dependency, so keep the auth publication on hold until a patched version passes.

## Draft review

Claude Opus found that the auth merges exceeded the spec and that the passing scan does not print advisory IDs. Source and patch inspection confirmed those findings. The plan now ends at fresh auth CI, checks the passing scan test by name, names the three GHCR-dependent jobs, assigns branch integration and committing to the manager, and lists the upstream lockfile changes to preserve. Actual owner-authored registry access and scan results remain for CI to verify.

## Deviations

None yet.

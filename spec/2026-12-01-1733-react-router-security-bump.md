---
status: approved
issue: 1733
intent: intent/2026-12-01-1733-react-router-security-bump.md
---

# Spec — Publish the exact TFactory React Router security bump

## Design

Apply the full dependency patch from [Dependabot #1730](https://github.com/olafkfreund/TFactory/pull/1730) at head `055fc70f65120ee731718413da02c6de823f456e` on an owner-authored branch targeting `dev`. The patch updates the React Router requirement in `apps/frontend-web/package.json` from `^8.3.0` to `^8.5.1` and updates workspace resolutions in the root `package-lock.json`. Keep the paired lockfile changes exactly as reviewed upstream. If the patch no longer applies cleanly to current `dev`, stop and inspect the overlap before changing scope.

When normal CI passes and the dependency PR lands, integrate updated `dev` into [auth PR #1732](https://github.com/olafkfreund/TFactory/pull/1732) and require a fresh green run. Keep the downstream Factory auth PR waiting for the published compatible TFactory source.

## Alternatives rejected

- Merge #1730 directly. Two CI attempts failed to pull the pinned GHCR image with HTTP 403.
- Fold the dependency update into #1732. The advisory originates on `dev`, and an independent fix gives CI and rollback a smaller change to verify.
- Change registry permissions or CI security gates. An owner-authored run can test the existing controls without requiring infrastructure changes.

## Risks

The Router minor update changes workspace dependency resolution and could affect frontend navigation or build output. The owner-authored run can still fail to pull GHCR. The PR must stay open if any gate fails.

## Verification

Compare the two-file implementation patch with the pinned Dependabot change and run `git diff --check`. Install from the root lockfile and run the existing frontend checks. Require the normal PR checks, including P0 Docker acceptance and the vulnerability scan, to pass on the owner-authored head before merge. Confirm the Docker scan clears CVE-2026-139995 and CVE-2026-139996, then verify #1732 again on updated `dev`.

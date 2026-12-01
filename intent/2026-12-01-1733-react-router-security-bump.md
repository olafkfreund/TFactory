---
status: approved
issue: 1733
author: olafkfreund
---

# Intent — Publish the exact React Router security bump

## Problem

TFactory's Docker acceptance gate blocks auth PR #1732 because dev uses React Router 8.3.0 and Trivy reports CVE-2026-139995 and CVE-2026-139996. Dependabot #1730 proposes 8.5.1, but the Docker build could not read the pinned GHCR image in either attempt. The auth PR successfully pulled the same image. [Failed auth PR check](https://github.com/olafkfreund/TFactory/actions/runs/46666382860/job/142709341553)

## Proposed outcome

An owner-authored PR applies the exact frontend manifest and lockfile changes from Dependabot #1730 and passes normal CI on current dev. The tested dependency bump can then land and allow auth PR #1732 to be rechecked.

## Affected users and systems

TFactory frontend dependency resolution, its Docker and supply-chain CI gates, and the acceptance designer publication.

## Constraints

Preserve the upstream bump exactly. Use the normal CI and branch protection. Merge only after checks pass. Separate the dependency update from the auth implementation. No production change or metered live pilot is part of this task.

## Open questions

Whether the owner-authored run can access the pinned GHCR image must be verified by CI.

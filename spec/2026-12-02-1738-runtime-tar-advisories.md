---
status: approved
issue: 1738
intent: intent/2026-12-02-1738-runtime-tar-advisories.md
---

# Spec — Repair the npm archive path in the TFactory runtime image

## Design

Inventory the full P0 runtime image report by package, installed path and fixed version. The existing test prints only five of 17 findings. The pinned Node stage contains npm 11.19.1 with `tar` 7.5.22 at `/usr/local/lib/node_modules/npm/node_modules/tar`, which the Dockerfile copies into runtime. Registry resolution of the three pinned global CLI packages did not identify another `tar` copy. The runtime image scan is the authority for the complete set.

Keep the existing Node engine and normal image scan. Prefer an exact package version of npm that natively consumes patched `tar` if available when implementing. The current npm releases checked still declare tar 7.x. If a supported pairing is unavailable, adapt only the npm and pacote archive calls that depend on the old streaming interface and install exact `tar` 8.0.2 through the existing Docker runtime npm vendor mechanism. Pin the inputs and assert the expected npm and tar identities before changing the tree so a future upstream change fails cleanly. Use tar's native archive facilities and preserve npm's extraction, integrity, streaming and error handling. Keep the compatibility layer confined to the runtime toolchain. If package paths show another affected component, or the adaptation cannot preserve those guarantees, return with that evidence before broadening the fix.

The upstream tar release uses Web Streams for archive creation. A disposable local probe using npm 11.19.1 and Node 26 confirmed that replacing the package alone leaves `npm --version` working but breaks `npm pack` with `tar.c(...).on is not a function`. The first five logged advisories are fixed in 8.0.0. The additional high-severity CVE-2026-140240 requires 8.0.2. [Additional advisory](https://github.com/advisories/GHSA-7c32-79xj-j3jp) [Representative advisory](https://github.com/advisories/GHSA-qv2w-fc3h-pm27)

The exact dev baseline also reports four OpenSSL findings across `openssl-4.0-libcrypto` and `openssl-4.0-libssl` 4.0.3-r2. Upgrade only those two packages in the root runtime Dockerfile to at least 4.0.4-r0. The approved base digest stays pinned. The existing base refresh currently fails on a Python package conflict. A disposable baseline container completed the targeted upgrade, and curl and Python both reported OpenSSL 4.0.4 afterward.

## Alternatives rejected

- Add a scanner exception. The advisories have a published fix and the runtime image gate is a prerequisite for merging #1737.
- Replace the vendored package without adapting its consumers. The isolated `npm pack` check demonstrated an incompatible interface.
- Change the application lockfile. The confirmed affected copy belongs to npm's own runtime installation.
- Remove npm or change the package manager. Runtime agents and existing build workflows rely on npm behavior.

## Risks

An archive compatibility change can break npm packing, installation, streaming error handling or extraction protections even when npm reports its version successfully. Keep the full report, normal CI and workflow exercises as release gates. Do not treat a local tarball probe as full image evidence.

## Verification

Build and inspect the exact runtime image. Verify the two OpenSSL packages reach at least 4.0.4-r0, that curl and Python still load OpenSSL, and that every flagged package path resolves to a patched version and the normal P0 runtime scan passes. Exercise `npm pack`, locked install, local package extraction and rejection of invalid archives with isolated fixtures. Require compatible Node/npm versions, the existing Claude/Codex/Gemini CLI checks, the frontend-lockfile scan and normal PR CI. After the fix merges to `dev`, refresh auth PR #1737 and verify its P0 scan again. No deployment or provider smoke is part of this task.

---
status: approved
issue: 1738
spec: spec/2026-12-02-1738-runtime-tar-advisories.md
coders:
  2: codex # Implement the exact runtime npm package and compatibility changes after inventory.
  3: codex # Add focused runtime npm compatibility checks to the existing Docker test suite.
tiers:
  1: "heavy — manager inventories fixable findings and validates the chosen package pairing"
  2: "heavy — changes archive extraction and a supplied runtime toolchain"
  3: "standard — isolated compatibility and failure checks on the built runtime image"
  4: "heavy — manager verifies CI and publishes a runtime dependency change"
reviewers:
  - claude # Review the package provenance, extraction controls, and proof of compatibility.
  - claude # Independently review the image diff and check coverage.
files:
  - intent/2026-12-02-1738-runtime-tar-advisories.md
  - spec/2026-12-02-1738-runtime-tar-advisories.md
  - plan/2026-12-02-1738-runtime-tar-advisories.md
  - Dockerfile
  - docker/npm-tar-compat.cjs # Only needed if no compatible upstream npm build is available.
  - tests/docker/test_p0_supply_chain.py
dependencies:
  - Dockerfile # Exact npm or bundled tar release and compatibility input.
---

# Plan — Clear the TFactory runtime npm tar advisories

The required P0 runtime-image scan on #1737 initially reported 17 fixable high findings. The exact dev build and current CI rerun found those 17 tar findings plus four OpenSSL findings. Its first five are npm tar advisories fixed in 8.0.0. The unchanged Dockerfile copies npm 11.19.1 and tar 7.5.22 from the pinned Node stage. An isolated probe confirmed that an unadapted tar 8.0.0 replacement breaks `npm pack`. Preserve digest pins, the current Node engine, the existing npm behavior and all scanner gates. A frontend or application lockfile change cannot address the confirmed npm runtime copy.

## Steps

1. **Locate each finding and select the smallest safe fix.** The manager builds the P0 runtime from the clean `origin/dev` base with the same options as `tests/docker/conftest.py:27` and `tests/docker/helpers.py:53`. Use Trivy v0.73.0 pinned in `.github/workflows/ci.yml:677–681` and the normal fixable high/critical flags from `tests/docker/test_p0_supply_chain.py:81`. Save the full JSON report in scratch, outside the checkout. Record only the package, installed path/version and fix version under Deviations. Check that the affected location includes the npm tree at `/usr/local/lib/node_modules/npm/node_modules/tar`. Compare available stable npm releases with official package metadata and inspect their actual packed tree, including nested copies. If a compatible exact npm release natively contains patched tar, prefer it and omit the compatibility file. Otherwise use the focused compatibility branch below. Compare the packed tar metadata with the registry. The packed 8.0.2 declares Node >=22 and has no runtime dependencies. Stop if its archive metadata or integrity differs. Treat the two approved OpenSSL packages as part of the scoped change. For any other uncovered finding, stop and bring the package paths to the owner. An unexpected scan failure is not evidence that the confirmed package fix is sufficient.
2. **Patch the shipped npm runtime and the two OpenSSL packages.** In `Dockerfile:74–127` use the existing pinned runtime-vendoring pattern, leaving the existing brace-expansion/undici block unchanged. Install the complete exact npm package, including its bundled dependency tree, if one passes step 1. Reassert the patched brace-expansion and undici versions through the existing block. Otherwise pack exact `tar@8.0.2` with scripts disabled and verify its SHA-512 integrity from the tarball bytes before extraction: `sha512-1keL/dBVXwzliTinVjILeV/qZ2K3NNVFpg4JM1h3REOUJFamSLZmzVbCJXS6mF91//NwSaCbQ0gqmNwzE+ExCA==`. Copy `docker/npm-tar-compat.cjs` explicitly into the runtime stage near the existing npm vendor block and use it for a build-time adaptation of the exact shipped npm 11.19.1 consumer sources. Verify the expected npm and old tar identities and the original source contexts before altering files. If a context differs, fail the build. Keep the existing npm archive options and integrity behavior. Adapt archive creation in `node_modules/pacote/lib/dir.js`, extraction in `node_modules/pacote/lib/fetcher.js`, listing and staged manifest reads in `lib/utils/tar.js` and `lib/commands/stage/download.js`, diff creation and reading in `node_modules/libnpmdiff/lib/tarball.js` and `node_modules/libnpmdiff/lib/untar.js`, and local and streamed header extraction in `node_modules/node-gyp/lib/install.js` to tar 8's native stream APIs. Recheck the complete import inventory against these seven files before editing. Use tar 8's documented source-input and entry-body interfaces and Node/Web stream conversion at the boundaries. Do not implement archive parsing or suppress errors. Preserve path restrictions, entry filtering, modes, links policy, stream backpressure and error propagation. If equivalent safe behavior cannot be demonstrated within these consumer seams, stop with the missing behavior. Reuse Node's stream facilities, remove the vulnerable copy inside the image, assert installed versions and keep `npm --version`. Run the repair before the existing global CLI install at `Dockerfile:229`, which also exercises registry extraction through pacote. In the root runtime stage while running as root, add only `openssl-4.0-libcrypto>=4.0.4-r0` and `openssl-4.0-libssl>=4.0.4-r0` with `apk add --no-cache`. Leave the application workspace lockfile, CI scanner policy and base image digests unchanged.
3. **Exercise the actual runtime.** Extend `tests/docker/test_p0_supply_chain.py` using its built-image fixture. Exercise a deterministic temporary benign package through `npm pack`, lock generation, `npm ci`, and require/import of the extracted package. Invoke `docker run --rm --network none` directly with the built image and a fixed shell script that creates its fixture inside the container. Do not extend the shared Docker helper or mount host credentials, caches, or fixture directories. Assert pack contents and invalid-archive rejection without an output installation. Verify archive listing and staged manifest behavior with local archive fixtures at the changed seams. Exercise `npm diff` on two local package versions and node-gyp header extraction from a local header fixture without a network download. Exercise both path-based and stream-based tar inputs at the node-gyp seam. The registry-dependent global CLI install is an additional extraction check. Assert both upgraded OpenSSL packages and confirm curl and Python can load OpenSSL. Test each changed seam, including integrity and packaging error propagation. Keep the existing `test_trivy_no_high_critical`, frontend lockfile scan and CLI checks intact. Confirm the full patched image report has no fixable high/critical findings. If an upstream npm release was selected, run the same canary and scanner checks against that package.
4. **Publish and recheck.** The manager runs the checks below and obtains explicit branch-push authorization under TFactory rules. Open a PR against `dev` with `Closes #1738` and links to the three artifacts. Require ordinary CI on the exact PR head, including P0 acceptance, before a separately authorized merge. Once merged, refresh auth PR #1737 with the patched `dev`, verify its runtime and frontend scans and require fresh green CI before using the previously approved auth merge. Hand the compatible auth revision back to Factory #3978 after verifying ancestry on `origin/dev`. No deployment, cluster action or provider call is approved here.

## Tests

- `git diff --check`. Confirm only the declared files changed. Run the Docker targeted canary from step 3 and the dependency/CLI version assertions against the built runtime.
- Use the same `pytest tests/docker/ -m docker -v` gate as `.github/workflows/ci.yml:713`. Match the workflow's Trivy release and flags. Verify the normal P0 runtime and frontend-lockfile checks passed on the exact PR head and capture the scanned package/version summary.
- For edited Python tests, run the installed pinned Ruff formatting and lint checks. Verify PR CI does not skip the relevant Docker canary and that the existing Node, npm and Claude/Codex/Gemini CLI checks pass.
- Re-run #1737 against updated `dev`. Verify the runtime and frontend scans pass before accepting the preserved auth approval and handoff to Factory.

## Rollback

Hold the auth PR and stop rollout if any archive operation or scan fails. If a merged change regresses runtime behavior, revert it through normal CI and keep the auth publication on hold until a patched image passes. Preserve sanitized scan evidence and keep the security gate in force.

## Draft review

Claude Opus rated the first draft NOT READY because it covered four of seven tar consumers and left artifact integrity and offline container mechanics underspecified. The manager confirmed the seven exact imports, verified that the public tar 8.0.0 archive hash matches npm registry metadata and that the archive has no runtime dependencies. This draft adds the missing consumers, offline canaries, explicit COPY and hash checks. The original Docker digest and CI count were verified separately. The complete runtime finding inventory and migrated npm workflows remain unverified until implementation.

## Deviations

None yet.

The owner approved pinning tar 8.0.2 after CVE-2026-140240 was confirmed to affect 8.0.0. The 8.0.2 package archive matches its registry SHA-512 integrity and declares Node >=22 with no runtime dependencies. Compatibility and scan gates are unchanged.

Exact dev baseline 9fc3af5c built locally after a warm-cache retry. The full pinned Trivy report and the GitHub P0 rerun agreed on 21 findings: 17 at npm's bundled tar 7.5.22 package path, and two each at openssl-4.0-libcrypto and openssl-4.0-libssl 4.0.3-r2. The owner approved the targeted upgrade. A disposable baseline container upgraded only these libraries to 4.0.4-r0, and curl and Python both loaded OpenSSL 4.0.4.

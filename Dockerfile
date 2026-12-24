# =============================================================================
# TFactory — Chainguard distroless build
# =============================================================================
# Epic #26 (issue #27): port from the legacy Ubuntu Dockerfile to a
# Chainguard base. Each P0 chunk turns one or more tests in tests/docker/
# from skipped → passing.
# =============================================================================

# ---------------------------------------------------------------------------
# Stage 1: Build the React frontend
# ---------------------------------------------------------------------------
# Digest is the OCI image-index (manifest-list) sha256 so multi-arch buildx
# (P0.6) can still resolve the right platform manifest. The version tag is
# kept alongside the digest as a human hint and is ignored by docker when a
# digest is present.
#
# Why not cgr.dev/chainguard/node (AIFactory#1091): this stage was pinned to
# `node:latest-dev@sha256:...`, which cannot work. Chainguard rebuilds
# `latest-*` continuously and garbage-collects superseded digests, so the pin
# 404s within days and `load metadata` fails before the build starts. The
# usual answer -- pin a versioned tag by digest -- is not available: the
# public Chainguard catalog publishes only `latest`, `latest-dev`,
# `latest-slim`, `next` and `next-dev` for node; `node:24-dev` and `node:24`
# both 404, because versioned tags are a paid Production-tier feature under a
# customer-specific org path. Docker Official Images do retain superseded
# digests for versioned tags (node:24.0.0-bookworm-slim from May 2025 still
# resolves), so a pin here survives while staying reproducible.
#
# node >= 24.0.0 and npm >= 10 are required by the root package.json
# `engines`. Keep a glibc variant: an Alpine/musl image would need the
# `-musl` Rollup native binaries rather than `-gnu`.
# Nothing from this stage ships -- only apps/web-server/static is copied into
# the runtime stage -- so the base's CVE posture is not part of the attack
# surface. The runtime stage stays on Chainguard, where it does matter.
# Digest bumps land via Dependabot PRs (.github/dependabot.yml).
FROM docker.io/node:26-bookworm-slim@sha256:c8fedd782bcd1b68d8a7d1ed2577b5f820eba820871323f605292651ff11e3c6 AS frontend-build

USER root
WORKDIR /build

# Workspace-aware install via root package + the frontend's package.json
COPY package.json package-lock.json ./
COPY apps/frontend-web/package.json apps/frontend-web/

RUN npm ci --workspace=apps/frontend-web

COPY apps/frontend-web/ apps/frontend-web/

# vite.config.ts: build.outDir = '../web-server/static'
RUN mkdir -p apps/web-server/static \
 && cd apps/frontend-web \
 && npm run build

# ---------------------------------------------------------------------------
# Stage 2: Runtime (Chainguard Python, dev variant for now — minimal split
# happens in P0.5 once we know what the runtime *actually* needs)
# ---------------------------------------------------------------------------
# Runtime Node comes from the official image, not apk (Factory#1710). Same
# digest as frontend-build, so both move together in one Dependabot bump.
FROM docker.io/node:26-bookworm-slim@sha256:c8fedd782bcd1b68d8a7d1ed2577b5f820eba820871323f605292651ff11e3c6 AS node-runtime

FROM ghcr.io/olafkfreund/tfactory-base:runtime-20261223-1a139cb@sha256:9a43d9df91b259d0223640808a0e77e10e8eb7a01b97ab7bda9e881eb0c6fc71 AS runtime

USER root

# Wolfi packages are installed in docker/base.Dockerfile.

# Node from the official image (Factory#1710). apk `nodejs` is rebuilt on the
# rolling index against the newest glibc, while this base pins glibc exactly in
# /etc/apk/world, and apk deps are unversioned sonames. apk node needed exactly
# the image's GLIBC_2.44 (zero headroom) and broke every PR on 2026-09-03. The
# official binary needs GLIBC_2.28 and only libc/libm/libdl/libpthread/
# libstdc++/libgcc_s/libatomic (all in the base); libuv/OpenSSL/ICU are bundled.
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
# Patch in the copying layer so the original tar is absent from runtime layers.
COPY docker/npm-tar-compat.cjs /tmp/npm-tar-compat.cjs
RUN --mount=type=bind,from=node-runtime,source=/usr/local/lib/node_modules/npm,target=/tmp/npm-original \
    M=/usr/local/lib/node_modules/npm \
 && mkdir -p "$M" && cp -a /tmp/npm-original/. "$M/" \
 && node "$M/bin/npm-cli.js" pack tar@8.0.2 --ignore-scripts --pack-destination /tmp --cache /tmp/npm-tar-cache >/dev/null \
 && node -e "const fs=require('node:fs'), crypto=require('node:crypto'); require('node:assert/strict').equal(crypto.createHash('sha512').update(fs.readFileSync('/tmp/tar-8.0.2.tgz')).digest('base64'),'1keL/dBVXwzliTinVjILeV/qZ2K3NNVFpg4JM1h3REOUJFamSLZmzVbCJXS6mF91//NwSaCbQ0gqmNwzE+ExCA==')" \
 && node /tmp/npm-tar-compat.cjs "$M" \
 && rm -rf "$M/node_modules/tar" && mkdir "$M/node_modules/tar" \
 && tar xzf /tmp/tar-8.0.2.tgz -C "$M/node_modules/tar" --strip-components=1 \
 && node -e "require('node:assert/strict').equal(require(process.argv[1]).version,'8.0.2')" "$M/node_modules/tar/package.json" \
 && rm -rf /tmp/npm-tar-cache /tmp/tar-8.0.2.tgz /tmp/npm-tar-compat.cjs
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
# .nvmrc is the one declaration of the Node major: fail the build on drift.
COPY .nvmrc /tmp/.nvmrc
RUN want="$(tr -dc '0-9.' < /tmp/.nvmrc | cut -d. -f1)" \
 && have="$(node -p 'process.versions.node.split(".")[0]')" \
 && [ -n "$want" ] && [ "$want" = "$have" ] \
 || { echo "Node major drift: .nvmrc=$want runtime=$have (Factory#1710)"; exit 1; } \
 && rm /tmp/.nvmrc

# Wolfi packages are installed in docker/base.Dockerfile.

# The npm copied from the node-runtime stage above ships with VENDORED deps carry HIGH CVEs
# that the P0 Trivy gate rejects. Measured in the running image:
# /usr/local/lib/node_modules/npm/node_modules holds brace-expansion 5.0.9 and
# undici 6.28.0, and Trivy attributes all three findings to exactly that path:
#
#   HIGH CVE-2026-102276  brace-expansion 5.0.9 -> 5.0.10   (stack exhaustion)
#   HIGH CVE-2026-102278  brace-expansion 5.0.9 -> 5.0.11   (uncontrolled recursion)
#   HIGH CVE-2026-19534   undici 6.28.0 -> 6.28.1           (WebSocket DoS)
#   HIGH CVE-2026-109869  undici 6.28.1 -> 6.29.1
#   HIGH CVE-2026-93750   http-cache-semantics 4.2.0 -> 4.3.0
#
# These are npm's own bundle, not a dependency of this application, so no
# lockfile of ours can clear them — and no npm release does either. Measured
# against the registry in AIFactory#1637: 11.19.1, 11.21.0 and 12.2.0 (latest)
# all still bundle the vulnerable versions. Waiting for a newer npm waits
# forever.
#
# Patched versions of the PACKAGES do exist (brace-expansion 5.0.12, undici
# 6.29.1); they are simply in no npm tarball. So replace npm's vendored copies
# rather than allow-listing the CVEs: a .trivyignore entry is for "no known
# patched version exists", which is false here, and silencing the report would
# leave the vulnerable code in an image that runs npm against untrusted
# repository content.
#
# Ported verbatim from AIFactory's Dockerfile (#1637, merged), which is the same
# fix for the same bundle at the same path. If you change one, change both.
#
# The asserting `node -e` is load-bearing, not decoration: a `for` loop exits
# with the status of its LAST iteration, so a brace-expansion failure followed
# by an undici success would exit 0 and ship an unpatched bundle. The trailing
# `npm --version` proves npm still runs after the surgery.
RUN M=/usr/local/lib/node_modules/npm/node_modules \
 && for p in brace-expansion@5.0.12 undici@6.29.1 http-cache-semantics@4.3.0; do \
      n="${p%@*}"; \
      npm pack "$p" --pack-destination /tmp >/dev/null \
   && rm -rf "$M/$n" && mkdir -p "$M/$n" \
   && tar xzf /tmp/"$n"-*.tgz -C "$M/$n" --strip-components=1 \
   && rm -f /tmp/"$n"-*.tgz; \
    done \
 && node -e "const want={'brace-expansion':'5.0.12','undici':'6.29.1','http-cache-semantics':'4.3.0'}; let bad=0; for (const [n,v] of Object.entries(want)) { const got=require('/usr/local/lib/node_modules/npm/node_modules/'+n+'/package.json').version; console.log(n, got, got===v?'ok':'EXPECTED '+v); if (got!==v) bad=1; } process.exit(bad)" \
 && npm --version

# Node must come only from the node-runtime COPY above, never from apk: an apk
# nodejs would be rebuilt against a glibc newer than this base pins and break
# the build (Factory#1710). Checked AFTER the apk block, where it could appear.
RUN if apk info 2>/dev/null | grep -q '^nodejs'; then \
      echo "apk nodejs is installed; runtime Node must come from node-runtime (Factory#1710)"; exit 1; \
    fi

# Epic #44 R3 — optionally bundle the rmux binary.
#
# Build args:
#   WITH_RMUX=false   (default — bank-pilot image; no rmux binary at all)
#   WITH_RMUX=true    (dev/demo image; pins rmux v0.3.1 by SHA-256)
#
# CI matrix builds both: ``tfactory:vX`` (default) and ``tfactory:vX-rmux``.
# Bank-pilot image's Trivy report + Syft SBOM contain no rmux components.
#
# Arch support: only ``x86_64-unknown-linux-gnu`` is available upstream as
# of v0.3.1 (no aarch64 Linux build yet — tracked in Helvesec/rmux roadmap).
# ARM64 builds fail-fast with a clear message rather than silently install
# the wrong binary.
ARG WITH_RMUX=false
ARG RMUX_VERSION=0.3.1
# SHA-256 of rmux-v0.3.1-x86_64-unknown-linux-gnu.tar.gz from upstream
# SHA256SUMS file.  Bump together with RMUX_VERSION on upgrades.
ARG RMUX_SHA256_AMD64=511d3caceea4fcbc1458877a192efffcde5ceb1455f040f1a79c63ab00804cf8
RUN set -eu; \
    if [ "$WITH_RMUX" = "true" ]; then \
      arch="$(uname -m)"; \
      case "$arch" in \
        x86_64) \
          target="x86_64-unknown-linux-gnu"; \
          sha="${RMUX_SHA256_AMD64}" \
          ;; \
        *) \
          echo "WITH_RMUX=true: unsupported arch '$arch' (rmux v${RMUX_VERSION} ships x86_64 Linux only)" >&2; \
          exit 1 \
          ;; \
      esac; \
      curl -fsSL --retry 5 --retry-max-time 300 "https://github.com/Helvesec/rmux/releases/download/v${RMUX_VERSION}/rmux-v${RMUX_VERSION}-${target}.tar.gz" \
           -o /tmp/rmux.tar.gz; \
      echo "${sha}  /tmp/rmux.tar.gz" | sha256sum -c -; \
      mkdir -p /tmp/rmux-extract; \
      tar -xzf /tmp/rmux.tar.gz -C /tmp/rmux-extract; \
      find /tmp/rmux-extract -name rmux -type f -executable -exec install -m 0755 {} /usr/local/bin/rmux \; ; \
      rm -rf /tmp/rmux.tar.gz /tmp/rmux-extract; \
      /usr/local/bin/rmux -V; \
    else \
      echo "rmux integration not bundled (WITH_RMUX=false — bank-pilot image)"; \
    fi

# Project layout (keeping the legacy path under /home/projects for minimum
# diff with the existing Dockerfile; P0.4 may relocate to /app under nonroot)
RUN mkdir -p /home/projects/MagesticAI \
 && chown -R nonroot:nonroot /home/projects

# Copy project sources (respects .dockerignore)
COPY --chown=nonroot:nonroot . /home/projects/MagesticAI/

# Copy built frontend assets from Stage 1
COPY --from=frontend-build --chown=nonroot:nonroot \
    /build/apps/web-server/static/ \
    /home/projects/MagesticAI/apps/web-server/static/

# Drop to nonroot for venv + npm config (writeable paths only)
USER nonroot

# Configure npm global install dir under the nonroot home
RUN mkdir -p /home/nonroot/.npm-global \
 && npm config set prefix /home/nonroot/.npm-global

# Bake the provider coder CLIs into the image (#791) so the control-plane boot
# never npm-installs them. The install-clis init container did this at pod start
# and, on a slow/hung npm registry, ran 8+ min and stalled the whole rollout —
# stranding in-flight specs. .npm-global/bin is already on PATH (below). Versions
# are pinned here now; a bump is an image rebuild + canary, same as any other
# dependency.
#
# The pins are watched by the hub `agent-CLI freshness` job
# (Factory/scripts/check_cli_freshness.py --open-bump-pr), which proposes bumps
# as `chore/agent-cli-pins` across all three service repos at once and never
# merges them, plus factory-gitops/.github/workflows/cli-canary.yml, which
# asserts every repo pins all three CLIs identically and that each pin installs
# and launches.
#
# NOT Dependabot, whatever an earlier version of this comment claimed
# (factory-gitops#206). Dependabot's Dockerfile parser reads `FROM` lines only —
# no package-ecosystem parses shell arguments inside a RUN layer, so it cannot
# see the `@version` on the npm install below and never could. It does cover the
# `FROM` lines in this file, and nothing else in it.
#
# `install.cjs` is NOT redundant with the npm postinstall (Factory#383). The
# postinstall downloads the 275 MB platform-native binary correctly, but leaves
# `bin/claude.exe` as the 11-line stub that ships in the package — a script whose
# whole body prints "native binary not installed" and exits 1. So `claude` on
# PATH was broken in every control-plane pod while the binary underneath it ran
# fine, and the stub's own error blames --ignore-scripts / --omit=optional,
# neither of which is used here. Re-running install.cjs completes the swap.
#
# `claude --version` is the point of the fix, not decoration: this shipped broken
# because nothing asserted the CLI works. Full path, since PATH is set for the
# runtime user rather than for RUN.
RUN npm install -g \
        @anthropic-ai/claude-code@2.1.353 \
        @openai/codex@0.179.0 \
        @google/gemini-cli@0.74.1 \
 && node /home/nonroot/.npm-global/lib/node_modules/@anthropic-ai/claude-code/install.cjs \
 && /home/nonroot/.npm-global/bin/claude --version \
 && npm cache clean --force \
 && ln -sf /home/nonroot/.npm-global/bin/gemini /home/nonroot/.npm-global/bin/antigravity

# Single Python venv shared by web-server and backend scripts (matches
# agent_service.py's sys.executable expectations)
RUN python3 -m venv /home/projects/MagesticAI/.venv

# pip is removed from the venv in the same layer that finishes using it, and
# the base copies are apk-deleted in docker/base.Dockerfile. Ported from PFactory#679, which hit
# and solved this first; TFactory#1277 is the same two findings here.
#
# The two HIGH findings this clears are NOT project dependencies — nothing in
# either requirements file needs msgpack or constrains setuptools. Both are
# declared by pip 26.2.1's own vendored SBOM, `pip/_vendor/bom.cdx.json`
# (msgpack 1.1.2, GHSA-6v7p-g79w-8964; setuptools 70.3.0, CVE-2025-47273),
# which is what Trivy reads. A requirements pin therefore cannot touch them:
# verified by installing `msgpack>=1.2.1` and `setuptools>=78.1.1` into this
# venv and re-scanning — pip 26.2.1 ships 1.2.2 and 84.0.0 ALONGSIDE the
# vendored entries and Trivy still reports 1.1.2 and 70.3.0. No pip upgrade
# clears them either: 26.2.1 IS the latest release, and pip main still vendors
# setuptools 70.3.0.
#
# pip is build-time-only here — runtime never installs packages, and cluster
# egress allows apk + npm only, so an in-pod `pip install` could not reach PyPI
# anyway. `provider_runtime.install_argv` has a `sys.executable -m pip install`
# branch for the claude-agent-sdk; PFactory carries that identical branch and
# still removes pip, so this keeps the three services consistent.
# real_ladybug has no cp315 wheel: docker/base.Dockerfile builds one into
# /opt/wheels, and --only-binary keeps the compile out of this image (Factory#4000).
# Install that wheel by path first: --find-links alone would let a newer PyPI
# release win over the hash-pinned build. A 3.14 base has none and uses PyPI.
RUN if ls /opt/wheels/real_ladybug-*.whl >/dev/null 2>&1; then \
      /home/projects/MagesticAI/.venv/bin/pip install --no-cache-dir /opt/wheels/real_ladybug-*.whl; \
    fi
RUN /home/projects/MagesticAI/.venv/bin/pip install --no-cache-dir \
        --find-links /opt/wheels --only-binary real-ladybug \
        -r /home/projects/MagesticAI/apps/web-server/requirements.txt \
        -r /home/projects/MagesticAI/apps/backend/requirements.txt \
 && /home/projects/MagesticAI/.venv/bin/pip uninstall -y pip

# Wolfi packages are installed in docker/base.Dockerfile.

# Git identity for in-container worktree operations
RUN git config --global user.name "TFactory" \
 && git config --global user.email "tfactory@container"

# Persistent data directory
RUN mkdir -p /home/nonroot/.tfactory

# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
ENV APP_HOST=0.0.0.0 \
    APP_PORT=3102 \
    APP_BACKEND_PATH=/home/projects/MagesticAI/apps/backend \
    APP_PROJECTS_DATA_DIR=/home/nonroot/.tfactory \
    APP_DEFAULT_SHELL=/bin/bash \
    PYTHONUNBUFFERED=1 \
    PATH="/home/nonroot/.npm-global/bin:/home/projects/MagesticAI/.venv/bin:$PATH"

EXPOSE 3102

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:3102/api/health || exit 1

WORKDIR /home/projects/MagesticAI/apps/web-server

# Direct CMD — no shell wrapper. Egress control belongs in K8s NetworkPolicy
# (P4 of Epic #26), not in an entrypoint script. Runs as `nonroot` (uid 65532)
# from this point onwards.
#
# Explicitly clear the entrypoint inherited from cgr.dev/chainguard/python
# (which is `/usr/bin/python`) so `docker run image <cmd>` works portably.
# Absolute path to the venv python so we never depend on PATH ordering.
ENTRYPOINT []
CMD ["/home/projects/MagesticAI/.venv/bin/python", "-m", "server.main"]

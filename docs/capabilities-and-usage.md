---
layout: default
title: Capabilities and Usage
permalink: /capabilities-and-usage/
nav_order: 2
---

# TFactory — what it is, what it can test, and how to use it

This is an honest capability map. Every item is marked: **[Implemented]**, **[Partial]**,
**[RFC-only]** (designed, not built), or **[Absent]**. Where something is not supported,
this says so plainly rather than implying it.

## 1. What TFactory is

TFactory is the verification stage of the Factory line (the PARR pipeline). It
takes a spec (or an AIFactory build handoff) and autonomously generates tests, runs them
in an isolated sandbox, grades each test, and emits a ranked triage report plus a
completion event. **[Implemented]**

Pipeline (each stage is an agent in `apps/backend/agents/`):

```mermaid
flowchart LR
    I[Spec / AIFactory handoff<br/>+ optional RFC-0002 contract] --> P[Planner<br/>lane-tagged test_plan.json]
    P --> G[Gen-Functional<br/>generate test code per subtask]
    G --> E[Executor<br/>run each lane in a sandbox]
    E --> V[Evaluator<br/>grade each test on 5 signals]
    V --> T[Triager<br/>dedup, rank, commit/flag/reject]
    T --> C[Completion event -> CFactory + AIFactory handback]
```

Key property: side effects (git commit, PR comment) are **dry-run by default**; verdicts
are evidence, not blind commits.

## 2. What you can test

### Lanes [Implemented]
`unit`, `browser`, `api`, `integration`, `mutation` (`tools/runners/lane_dispatch.py`,
`test_plan/enums.py`).

### Frameworks and languages

| Framework | Language | Lanes | Status |
| --- | --- | --- | --- |
| pytest | Python | unit, api | Implemented |
| jest, vitest | TypeScript | unit | Implemented |
| playwright | TypeScript | browser (screenshots, video, trace) | Implemented |
| cypress | TypeScript | browser | Implemented |
| junit (Maven, or `gradle test`) | Java | unit and api, in a per-task Nix Job; mutation not measured in the Job | Implemented, not yet proven on a cluster; for an api suite no service is booted and no target URL is passed, so a suite that needs one fails |
| karate | Java | api | Generated, not run: the verdict is `flag` with a `not run:` reason |
| Gradle | Kotlin | unit, in a per-task Nix Job | Implemented |
| bats (+ shellcheck) | shell | unit, in a per-task Nix Job (mutation not measured) | Implemented |
| cloud-discover, cloud-prowler | cloud | integration | Implemented (CSPM, read-only) |
| cargo test | Rust | unit, in a per-task Nix Job (mutation not measured) | Implemented |
| Go | — | — | Absent |
| Swift | — | — | Refused ("no in-cluster Swift lane") |
| C#/.NET | — | — | RFC-only |

### Quality signals (the verdict) [Implemented]
Five signals feed the confidence score (`agents/confidence.py`): mutation (Python AST / TS Stryker / Java PIT), stability (3x re-run), semantic relevance (LLM), coverage delta and lint promotion. CI-parity and cross-run flaky-history are checked alongside. Verdict per test:
accept / flag / reject (`agents/evaluator.py`, `stability_runner.py`, `mutate_probe.py`,
`flaky_history.py`).

### Advanced testing — honest status
- Visual regression (Playwright `toHaveScreenshot`, baselines in the portal): **[Partial]** — Playwright only, manual baseline review; the RFC-0005 Nix Job now produces real screenshots automatically (see the Nix Reproducible Testing guide).
- Cloud posture (Prowler 5.x, AWS/GCP/Azure, 500+ CIS checks): **[Implemented]**
- Contract testing (Pact / consumer-driven): **[Absent]** — an `api` lane against a live URL exists, but no Pact/schema contracts.
- Performance / load (k6, Locust, JMeter, Gatling): **[Absent]** (out of scope by design).
- Chaos / fault injection (chaos-mesh, litmus, toxiproxy, pod-kill, partitions): **[Absent]** (out of scope; no code).
- Accessibility (axe-core, pa11y, Lighthouse): **[Absent]** (deferred).
- Application SAST/DAST of the code under test: **[Absent]** by design — delegated to dedicated security pipelines (DEC-002).

### Verification Assurance Level (the VAL ladder) [Implemented]
A single pass/fail collapses too much. Per RFC-0006 every run reports a
**Verification Assurance Level** — a ladder stating how far the result was
actually verified (suite executed → API/integration hit → browser-verified),
where a level is only claimable when the evidence for it exists. The Report tab
leads with it (e.g. `Verified to VAL-0. NOT verified: VAL-1 failed; VAL-2
not_run`), and a lane that did not run is `not_run`, never a silent pass. The VAL
gate keeps the verdict honest; the RFC-0015 traceability matrix maps each
requirement to the test and the VAL it earned. See the
[Portal Gallery]({{ '/gallery/' | relative_url }}) for the Report and Acceptance
tabs on a real run.

**VAL-3 disposable target (k8s-Job backend) [Implemented, default OFF].** VAL-3
verifies *effectful* behaviour against a real, disposable host — never
production. The k8s-Job backend runs each effectful VAL-3 command as an
ephemeral Kubernetes Job (create → watch → logs → delete), and is env-gated:

- `TFACTORY_VAL3_K8S_JOB=1` — enable the `k8s-job` backend (lazy-registered at
  provisioning time; with the flag unset nothing changes and VAL-3 stays an
  honest `not_run`).
- `TFACTORY_VAL3_K8S_JOB_IMAGE` — the runner image the Job uses (e.g. the
  tfactory-runner-nix image); required at provision time. The image needs
  `bash`, `curl`, `tar` with gzip, `timeout` and `find`.
- `S3_ENDPOINT` — the object store that carries the project to the Job and back;
  without it VAL-3 is `not_run`.

The commands work in a temporary copy of the project, without `.git`, `.env` and
`.env.*`. Other files in the project, including untracked ones, are sent to the
object store and the Job. What a command writes is there for the next command and
stays in that copy: the checkout is never changed. A file that a command deletes
or renames is back for the next one. Each command gets 480 seconds.

What a VAL-3 run produces: the plan's effectful commands execute inside the
Job, their logs become the run's evidence, the `val_block` records VAL-3 as
achieved (or failed) on that evidence, and the Job is torn down on every path
— including failure. A command that could not run (for example the project could not
be sent) is `not_run`, not a failure. So is one whose result was lost (an error from
the cluster); it may have run, and the reason says so. No
credentials are placed in the Job argv. The Job env holds two short-lived
presigned URLs, only for the run's own workspace archives, and
`automountServiceAccountToken` is false. Proven live (Factory#257) with a real
cross-node Job on the factory cluster, full teardown included.

### Verify execution model [Implemented — Job-native]
Verify runs as an ephemeral Kubernetes Job per task (the reference deployment sets `TFACTORY_VERIFY_EXEC=kubejob`; see [RFC-0017](https://factory.freundcloud.com/rfc/job-native-scale-out/), *Implemented*), in a contract-declared Nix
toolchain that matches the build environment, and the Job is torn down on every
path. Verify packs its workspace through the object store, and a pack failure
is recorded as `not_run` / `environment`
([v0.9.33](https://github.com/olafkfreund/TFactory/releases/tag/v0.9.33)).
Where there is no container runtime, a **host-venv pytest fallback** stages the
system-under-test into a scratch worktree and runs pytest in a host virtualenv,
collecting JUnit XML + coverage, so the verdict comes from a real execution and
not a skipped run. **[Implemented]**

## 3. Authentication and MFA

### Target auth in `.tfactory.yml` [Implemented]
Per-target `auth`: `bearer`, `basic`, `oauth2_client_credentials`, `serviceaccount`
(k8s SA token), `mtls`, `none`, and `ref` (points at a stored credential)
(`apps/backend/tfactory_yml/schema.py`). Multi-step / SSO login via ordered `LoginStep`
actions (`goto`/`click`/`fill_username`/`fill_secret`/`wait_for_url`). Playwright
`storageState` login-once is wired (log in once, reuse the session).

### Credential vault [Implemented]
`POST/GET/DELETE /api/test-credentials` stores `form` / `api_token` / `basic_auth` /
`totp` kinds, **encrypted at rest**, secret never returned after creation. Resolved at
run time via the broker (`env:NAME` | `vault:path#field` | `store:<id>` | cloud schemes)
and injected as env vars; all secret values are redacted from logs/artifacts.

### 2FA / MFA — the 4-class model (RFC-0007)
You do not defeat MFA. Each access is classified and routed:
- **A machine-native** (OIDC federation, service accounts, scoped tokens — no MFA in path): **[Implemented]** (native to the sandbox credential path).
- **B bootstrap-once** (device-code / refresh token / **TOTP seed stored as a secret**, codes generated in-process; captured `storageState`): **[Implemented]** — the `totp` kind is stored encrypted, storageState login-once works, and runtime RFC-6238 TOTP-code generation is wired into the auth flow via `fill_totp`.
- **C ephemeral target** (testcontainers / ephemeral Keycloak / disposable cloud project — no prod credential): **[Implemented for Keycloak]** — `agents/ephemeral_keycloak.py` provisions a disposable Keycloak with a preset OTP user and auto-teardown (proven: a real-IdP MFA login via the production `fill_totp` flow); testcontainers cover ephemeral deps. In-cluster Keycloak (k8s Job) + disposable cloud projects remain planned.
- **D un-automatable** (push approval, hardware key, SMS-to-a-person): **[Implemented as an honest refusal]** — `access_scope.py` maps these to "blocked" with a reason; the VAL gate keeps the result honest (never faked).

## 4. Testing services, including already-deployed Dev/UAT

TFactory can test a service it did not build, including a live Dev/UAT deployment. **[Implemented]**

- Point it at a target via `.tfactory.yml` `targets:` (`base_url`) or the
  `TFACTORY_TARGET_URL` override; the Executor health-gates the target before running.
- Target types: `http` (any reachable URL), Kubernetes (`kubectl port-forward` to a
  service via `KubernetesRuntime`), and docker-compose (`AppRuntime` brings the app + deps
  up, health-polls, tears down).
- Authenticate with a vault credential referenced by the target's `auth: {type: ref}`.
- Enable `egress: {enabled: true}` so the credential broker runs (default-deny otherwise).

To test an existing Dev/UAT endpoint by itself: declare the target + `base_url` (or set
`TFACTORY_TARGET_URL`), store its credentials, reference them, enable egress, and ingest a
spec describing what to verify. TFactory generates and runs the tests against that live
endpoint.

Deploying into a sandbox to test: local ephemeral dependencies via **testcontainers**
(Postgres/Redis/Kafka/MinIO) and docker-compose are **[Implemented]** for the integration
lane; provisioning a disposable cloud environment (Class C) is **[RFC-only]**.

## 5. Air-gapped systems

**[Partial].** The egress control is sound — default-deny, opt-in per `.tfactory.yml`, a
secret-free egress manifest (`tfactory_secrets.cli audit`), unit lane runs
`--network=none`, broker backends can be fully local (Vault / sops / age), and secrets are
redacted. But TFactory as shipped expects public internet at build/setup time: the Nix
flake input, PyPI (uv), npm, and Docker images all default to public sources. Running fully
air-gapped is achievable but requires ops setup: a private Nix binary cache + pinned flake
inputs, a private PyPI/npm mirror, and a local container registry with the runner images
pre-loaded. It does not ship pre-configured for that.

## 6. Creating a test plan from GitHub / GitLab issues

Honest status: ingestion is **text/spec-based**, not label-driven auto-discovery.

- **What works [Implemented]:** ingest a spec (acceptance criteria) as text via the API/MCP/CLI;
  PFactory has a `github_issue` / `github_discussion` body channel that accepts an issue
  body you pass in. Accepted formats: **Markdown** (bullets under an "Acceptance Criteria"
  heading, or `AC#N:` markers), **Gherkin** `.feature` (one scenario per criterion), and
  **EARS** ("shall" requirements). Format is auto-detected.
- **What is NOT there:**
  - A poller that watches GitHub issues by label and auto-ingests them: **[Absent]** — you pass the issue body in; nothing scrapes issues by label.
  - GitLab issue ingest: **[Absent]** (only a GitHub body channel exists).
  - A required-label schema to "pick up" an issue: **[Absent]** — ingest is label-agnostic; it reads the text content.

So the labels in `docs/tag-taxonomy.md` (`pfactory`, `handoff:tfactory`, `type:testing`,
`priority:*`, `area:*`) are written **by** PFactory when it emits approved plans
downstream; they are not an input filter that drives ingestion. To drive a plan from an
issue today: take the issue body (with an Acceptance Criteria section) and hand it to the
ingest API/MCP — the labels are for routing the result, not for selection.

## 7. Handing a test plan over for execution (Claude, VSCode, other tools)

Two equivalent front doors, both **[Implemented]**:

1. HTTP: `POST /api/specs/ingest` (TFactory web-server) with:
   `project_id`, `spec_id`, `spec_text`, optional `format`, `target_paths` (target-mode:
   name the modules under test), `source_branch` (build branch to check out), `ref`
   (branch, tag or commit to verify when there is no `source_branch`; defaults to the
   remote's default branch — see below), `contract`
   (a full RFC-0002 Task Contract — its `tfactory` and `environment` blocks are
   authoritative), and `git_url` (self-materializing: clone + register an unknown project).
   The auto-pipeline (plan, generate, evaluate, triage) runs on ingest.
   For a post-deploy proof run or a hand-made ingest, start from
   `scripts/proof-run-ingest.example.json`. A `contract` must pass the vendored task-contract
   schema (`TFACTORY_CONTRACT_SCHEMA_MODE`: `enforce` by default; `warn` logs and continues).
   Its PFactory Ed25519 signature (`signed_contract`, else `contract`) is checked against
   the `TFACTORY_CONTRACT_PUBKEY_<AUTHORITY>__<KID>` keys and the signed `provenance.repo`
   must match the request repo; `TFACTORY_CONTRACT_SIGNATURE_MODE` is `warn` by default
   (`enforce` rejects), and `TFACTORY_CONTRACT_RETIRED_KIDS` revokes a kid.
2. MCP: TFactory's MCP server exposes `task_create_from_spec` (the no-AIFactory front
   door), `task_create_and_run`, `task_status`, `task_rerun`, `report_get`,
   `project_create/list`. PFactory's MCP server exposes `plan_ingest`/`plan_process`/
   `plan_approve` for the planning side. This is how Claude, an IDE, or another agent hands
   work over — call the MCP tool or POST the spec.

The AIFactory build handoff uses the same `POST /api/specs/ingest` with `git_url` +
`source_branch` + the signed contract.
It also sends `source_sha`. A known `spec_id` answers `409`, except that a stopped
attempt, or an ended one that was not for this `source_sha` (and whose branch now
contains it), is replaced and its
verdicts and reports are kept as the previous run (#1952; see
`guides/spec-sources.md`).

Every ingest of a git project verifies a known commit (#1404). TFactory fetches
`source_branch`, else `ref`, else origin's default branch, resolves it to a commit and
verifies a detached per-run worktree at `<spec_dir>/.worktree`. The shared project
checkout is never switched, reset or cleaned. `status.json` and `context/source.json`
record `source_ref` and `source_sha`; `source_sha` is the commit the task GET reports.
A ref that cannot be fetched or resolved fails the run at ingest with `status: failed`,
`verify: not_run`, `failure_kind: environment` and the reason in
`source_checkout_error`. Only a project root that is not a git repo, with no `ref`,
is verified as it is on disk. The MCP `task_create_from_spec` tool takes the same `ref`.
A commit `ref` must be the full 40-character SHA; a short SHA cannot be fetched.
Sending both `ref` and `source_branch` is rejected with a `400` (#1416). The
per-run fetch ref `refs/tfactory/specs/<spec_id>` is deleted with the worktree once
the run is terminal.

## 8. Skills, and adding more

TFactory has testing "skills" in two senses:
- Playbook skills under `skills/testing/` (e.g. `integration-testing-testcontainers.md`) —
  reusable testing know-how the agents draw on.
- Framework skills in the registry: each `frameworks/<name>/descriptor.yaml` declares the
  language, lanes, runner image, manifest signals, test-path conventions, coverage
  strategy, an LLM context block, and per-language evaluator hooks.

To add a new testing framework/skill **[Implemented extension path]**:
1. Write `frameworks/<name>/descriptor.yaml` (copy an existing one; the registry validates
   it at startup — `framework_registry/validator.py`).
2. Build `docker/tfactory-runner-<name>/Dockerfile` with the framework + a coverage
   emitter; the image name must match the descriptor's `runtime.image`. (For the Nix path,
   the toolchain can instead come from the per-task flake — see the Nix guide.)
3. If the language is new, add `apps/backend/agents/lang_<language>/` with `preflight.py`,
   `flake_lint.py`, `mutate_probe.py` and wire them into the descriptor's
   `evaluator_hooks`.
4. Optionally add `frameworks/<name>/templates/*.tmpl` for generation.

The Planner detects the framework via `manifest_signals`, Gen-Functional injects the
`context_block`, the Executor runs the image, and the Evaluator dispatches the
language-specific hooks.

## 9. Operator notes: multi-tenant mode and the schema drift gate

### Multi-tenant mode [Implemented, default OFF]

Verification specs, runs, and verdicts can be tenant-scoped (#683):

- `TFACTORY_MULTI_TENANT` — truthy (`1`/`true`/`yes`/`on`) enables tenant
  resolution from the `X-Tenant-Id` header (stamped by the ingress /
  oauth2-proxy). Off (the default) everything resolves to `"default"` and
  behaviour is unchanged apart from the new field.
- Ingest (`POST /api/specs/ingest`) accepts an optional `tenant` field; an
  explicit payload tenant (AIFactory stamps it on handoff) always wins over the
  header — it is deliberate data, not an ambient value.

The tenant is written into the spec workspace (`context/source.json` +
`status.json`) and `GET /api/tfactory/tasks` filters by it when the flag is on.
Legacy rows without a tenant are lazily backfilled to `"default"`.

### Task-contract schema drift gate

The vendored `apps/backend/contracts/task-contract-v2.schema.json` must stay in
sync with the canonical Factory hub schema (`apis/task-contract.schema.json` on
the hub's main). A blocking CI step (`scripts/check_schema_drift.py`) enforces
this: it hard-fails when the canonical schema is not a subset of the vendored
copy (descriptions ignored).

Only a **transient** fetch failure — a read timeout or a DNS failure, which may
genuinely differ next run — soft-skips, and it says so loudly: a banner, a
GitHub `::warning` annotation on the checks page and a job-summary note, so a
gate that has quietly stopped running is visible. A **deterministic** fetch
failure — a TLS/certificate error (a TLS-inspecting proxy, a missing CA bundle),
a 404 on the pinned ref, malformed JSON — fails the step. It recurs on every
run, so skipping it would leave this gate permanently green while never once
running, and a silent skip is indistinguishable from a pass (#940, Factory#433).

If the gate fails: do **not** hand-edit the vendored file to appease it — sync
it from the hub. Copy the current canonical `apis/task-contract.schema.json`
from the Factory hub over the vendored copy, commit, and the gate goes green.
A drift failure means the hub contract moved and TFactory was validating
against a stale copy.

## 10. Summary — what to trust today

- Solid and live: spec/handoff ingest, plan + generate + run + grade + triage, unit/api/
  browser lanes for Python/TypeScript (Java and Kotlin unit lanes in-cluster), the five-signal verdict, testing live
  Dev/UAT targets with vault-backed auth, k8s/compose targets, cloud CSPM, the RFC-0005 Nix
  per-task toolchain with real browser screenshots, and MCP/HTTP handover.
- Partial / opt-in: ephemeral cloud targets, air-gapped operation,
  Java lane depth, visual-regression baseline review.
- Absent (be clear with stakeholders): chaos testing, performance/load, contract (Pact),
  accessibility, app SAST/DAST (delegated by design), GitLab issue ingest, and label-driven
  issue auto-discovery.

See also: "Nix Reproducible Testing" (the per-task toolchain + screenshots) and the fleet
"Reproducible test environments" + PFactory "Planning and Trust" guides.

---
status: approved
issue: 2015
spec: spec/2026-12-30-2015-dry-run-layouts.md
tiers:
  1: "heavy - decides what the deploy gate calls failed; no local check against a cluster"
  2: "standard - which files get which dry run, with tests"
  3: "heavy - changes what runs before the Job with the service account"
  4: "light - text only"
reviewers:
  - codex (plan)   # second view on the verdict rules and the isolation
  - codex (diff)   # the implementer's blind spots
files:
  - intent/2026-12-30-2015-dry-run-layouts.md
  - spec/2026-12-30-2015-dry-run-layouts.md
  - plan/2026-12-30-2015-dry-run-layouts.md
  - apps/backend/tools/runners/deploy_runner.py
  - apps/backend/agents/deploy_lane.py
  - apps/backend/agents/nix_env.py
  - tests/test_deploy_runner.py
  - tests/test_deploy_lane.py
  - tests/test_deploy_dry_run_job.py
  - tests/test_verify_job_settings.py
  - docs/environment-reference.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the server dry run accepts valid manifests of common layouts

`kubectl create --dry-run=server` must get only real manifests (Kustomize folders built, no chart files),
and an answer about the test cluster must be `not_run` with that answer. A rejected manifest stays
`failed`; in doubt it is `failed`. The Job with the service account still holds only manifests (#2014).
`TFACTORY_DEPLOY_DRYRUN_SA` stays off (#1920); do not add it to the settings a verify Job gets.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Kustomize folders are built and checked | tests of steps 2 and 3; the manager's cluster run | pre-merge |
| O2 no kubectl step for chart files | tests of step 2 | pre-merge |
| O3 a cluster answer is `not_run` with the reason | tests of step 1; the manager's cluster run | pre-merge |
| O4 a rejection is `failed`, also mixed | tests of step 1; the manager's cluster run | pre-merge |

## Steps

Every test command runs from the worktree root:
`MINE= /tmp/claude-1000/s/816111508701/scratchpad/bin/t2.sh /tmp/claude-1000/s/816111508701/scratchpad/venv-tf <out> <files>`

1. `apps/backend/tools/runners/deploy_runner.py`, `run_deploy_lane` (lines 433-444), and a helper
   `cluster_answer(output) -> str | None` above it.
   - Skip these lines: empty; `ensure CRDs are installed first`; starting `Warning: `; the whole line
     matching `\S+ created \(server dry run\)`.
   - Each other line must `fullmatch` one of these (`F` stands for `(error when creating "[^"]*": )?`):
     - `Error from server \(AlreadyExists\): .*`
     - `Error from server \(Forbidden\): F[\w.-]+( "[^"]*")? is forbidden: User "[^"]*" cannot create resource "[^"]*" in API group "[^"]*"( in the namespace "[^"]*"| at the cluster scope)`
     - `Error from server \(Forbidden\): F(cluster)?(role|rolebinding)s\.rbac\.authorization\.k8s\.io "[^"]*" is forbidden: user "[^"]*" \(groups=\[[^\]]*\]\) is attempting to grant RBAC permissions not currently held:`
       and, only after such a line, the following lines `\{(APIGroups|NonResourceURLs):.*\}(; resolution errors: .*)?`
     - `Error from server \(NotFound\): Fnamespaces "[^"]*" not found`
     - `(error: )?the namespace from the provided object "[^"]*" does not match the namespace "[^"]*"\..*`
     - `(error: )?error validating "[^"]*": error validating data: failed to download openapi: Get "[^"]*": (dial tcp|net/http: ).*`
     - `(error: )?(Unable to connect to the server: |The connection to the server ).*`
     - `(error: )?resource mapping not found for name: "[^"]*" namespace: "[^"]*" from "[^"]*": no matches for kind "[^"]*" in version "([^"/]+)/[^"]*"`
       and the group has a `.` and is not a built-in one: `admissionregistration.k8s.io`,
       `apiextensions.k8s.io`, `apiregistration.k8s.io`, `authentication.k8s.io`, `authorization.k8s.io`,
       `certificates.k8s.io`, `coordination.k8s.io`, `discovery.k8s.io`, `events.k8s.io`,
       `flowcontrol.apiserver.k8s.io`, `internal.apiserver.k8s.io`, `networking.k8s.io`, `node.k8s.io`,
       `rbac.authorization.k8s.io`, `resource.k8s.io`, `scheduling.k8s.io`, `storage.k8s.io`,
       `storagemigration.k8s.io`.
   - Return the matched lines (not the rule lines) joined with `; ` (at most 500 characters), or `None`
     when a line does not match or none matched. In `run_deploy_lane`, a `failed` step with
     `step.tool == "kubectl"`, a `returncode` that is not `None`, and an answer becomes `not_run` with that
     reason.
   - After the loop: if any result named `kubectl-create-dry-run` is `not_run`, the `passed` ones of that
     name become `not_run` too, reason `another kubectl dry run got no answer`.
   - `apps/backend/agents/nix_env.py`, `_run_deploy_job`: line 2312 becomes `{argv} 2>&1; echo ...`, so the
     error lines stay between the step's markers. `returncode` is `None` unless exactly one line of the log
     starts with `__DEPLOY_STEP_<i>_EXIT=` (a cut or forged log is then never `not_run`; `status` stays as
     today).
   - Tests in `tests/test_deploy_runner.py` (fail today): one `not_run` case per answer; `failed` for
     `The Deployment "a" is invalid: spec.selector: Required value`, for the same beside an
     `AlreadyExists` line, for a `* ` cause line, for a PodSecurity `Forbidden`, for a quota `Forbidden`,
     for `admission webhook "w" denied the request: configmaps is forbidden: User "x" cannot create resource
     "configmaps" ...`, for a wrong kind in `v1`, `apps/v1` and `networking.k8s.io/v1`, for a rule line
     without the escalation line, for an empty output, for `returncode=None`, and for a non-kubectl step
     with an `AlreadyExists` line. One test: a passed and a downgraded kubectl step give no `passed`
     kubectl step. In `tests/test_deploy_dry_run_job.py`: a log without the EXIT line gives
     `returncode is None`. The fake results need `returncode=1`.
     Real kubectl 1.37.4 lines to use (the first also comes without `error: `, one per file):
     `error: error validating "a.yaml": error validating data: failed to download openapi: Get "https://127.0.0.1:1/openapi/v2?timeout=32s": dial tcp 127.0.0.1:1: connect: connection refused; if you choose to ignore these errors, turn validation off with --validate=false`
     `Error from server (Forbidden): error when creating "r.yaml": roles.rbac.authorization.k8s.io "r" is forbidden: user "system:serviceaccount:factory:d" (groups=["system:serviceaccounts" "system:authenticated"]) is attempting to grant RBAC permissions not currently held:`
     `{APIGroups:[""], Resources:["secrets"], Verbs:["get"]}`
   → verify by `tests/test_deploy_runner.py tests/test_deploy_dry_run_job.py`
   Deps: none
   Traps: match whole lines only; a rejection quotes values of the manifest. The module is stdlib only.
   Skills: none

2. `apps/backend/tools/runners/deploy_runner.py` lines 233-238 and 307-335, and
   `apps/backend/agents/deploy_lane.py` lines 31 and 58-79.
   - Runner: `KUSTOMIZATIONS = ("kustomization.yaml", "kustomization.yml", "Kustomization")`. Drop
     `**/kustomization.yaml` from `_K8S_GLOBS`. Plain manifests are the files that match `_K8S_GLOBS` and
     are not named in `KUSTOMIZATIONS`, `Chart.yaml` or `values.yaml`: one step with `-f` each, only when
     there is one. For each file named in `KUSTOMIZATIONS` one step
     `("kubectl", "create", "--dry-run=server", "-k", "./<its folder>")` (`./.` for the root; no
     duplicates). Same step name, `VAL-2`. Remove the `-f .` fallback and the `_HELM_GLOBS` condition.
     Add `**/kustomization.yml` and `**/Kustomization` to the trivy `detect` (line 207), so the scan does
     not get lost when the manifests leave the list.
   - Discovery: add the two names to `_IAC_NAMES`. After the walk:
     - read each kustomization with `yaml.safe_load`, only when `path.resolve()` is inside
       `project_dir.resolve()`; an error or a non-mapping means no references;
     - its references are the strings in the lists `resources`, `bases`, `components` whose
       `os.path.normpath(folder / entry)` is a folder with a kustomization;
     - leave out every kustomization that is reachable through references from one that nobody names (so a
       cycle that nothing else names stays), and every `kind: Component`;
     - leave out other `.yaml`/`.yml` files below a folder with a kustomization;
     - below a folder with `Chart.yaml`, leave out `.yaml`/`.yml` files (kustomizations too) whose path
       from it starts with `templates`, `crds`, `charts` or `ci`, and `values*.yaml`/`values*.yml`
       directly in it; never `Chart.yaml` or `values.yaml`. Leave out nothing else for a chart.
   - Tests (fail today): overlay with patch and base → only the overlay kustomization is listed, one `-k`
     step, no `-f`; `kustomization.yml` gets a step; two kustomizations that name each other both get one; a
     chart alone, also under `k8s/`, has no kubectl step, also with a kustomization in `templates/`;
     `k8s/deploy.yaml`, `deploy/web.k8s.yaml` and an overlay beside a root chart keep their steps. Change
     `test_helm_chart_plans_template_and_dry_run` (line 130), which expects the step for a chart.
   → verify by `tests/test_deploy_runner.py tests/test_deploy_lane.py tests/test_lane_not_packed.py`
   Deps: 1
   Traps: `assert_dry_run` compares whole words, so keep the `./` (a folder called `patch`). `fnmatch`: `*`
   crosses folders and `**` is not special.
   Skills: none

3. `apps/backend/agents/nix_env.py`, `run_deploy_lane_via_nix` (lines 2405-2417).
   - For each kubectl step with `-k`, a build step `("kubectl", "kustomize", "./<folder>", "-o",
     ".tf_deploy/built-<n>.yaml")`. Order: first
     `_copy_manifests` for the planned kubectl steps (copies the plain files, unchanged by any Job); then
     run all build steps with `_run_deploy_job` on the sandbox without account, in the checkout; then
     `_copy_manifests` for the rewritten `-k` steps only; then the dry-run Job.
   - A build that did not pass is the result of its planned step (keep its status and output; a failed
     one has reason `kustomize build: exit <code>` and `returncode=None`, so it is never classified). For a passed one, the dry-run step is the planned
     argv with `-k <folder>` replaced by `-f .tf_deploy/built-<n>.yaml`.
   - Store the Job results under the planned argv, which `_run_fn` looks up.
   - Tests in `tests/test_deploy_dry_run_job.py` (fail today): the fake sandbox writes the `-o` files; the
     build Job has no account; the account Job holds only the built file and runs `-f`; a failed build
     gives a `failed` step and no dry run of it.
   → verify by `tests/test_deploy_dry_run_job.py tests/test_nix_env.py`
   Deps: 2
   Traps: never build in the Job with the account (#2014). `-o` needs the folder; `_run_deploy_job` makes
   `.tf_deploy`. Results keep the planned order.
   Skills: none

4. `docs/environment-reference.md` lines 153 and 197-199, `tests/test_verify_job_settings.py` line 45:
   the setting is held until #1920 turns it on, not for #2015; say that a Kustomize folder is built first.
   `CHANGELOG.md` under Unreleased.
   → verify by `tests/test_verify_job_settings.py`
   Deps: 1, 2, 3
   Traps: none
   Skills: none

Before the merge the manager runs the seven inputs of the issue, one with a rejected manifest beside an
existing object, and a `Role` with more rights than the account, in a verify-shaped Job with the dry-run account. A dry run creates nothing. The real answer
lines go into the tests of step 1; a line that does not match is fixed there.

## Tests

`tests/test_deploy_runner.py tests/test_deploy_lane.py tests/test_deploy_dry_run_job.py
tests/test_deploy_policy.py tests/test_lane_not_packed.py tests/test_nix_env.py
tests/test_verify_job_settings.py` → all pass.

## Rollback

Revert the commit. No data changes.

## Deviations

None yet.

## Evidence

## Review triage

- codex-plan r1: 12 findings
- codex-plan r1 F1 [blocker] "not reachable" did not match the real kubectl line => fixed (step 1, real line from kubectl 1.37.4)
- codex-plan r1 F2 a passed kubectl step could hide a not_run one => fixed (step 1, passed kubectl steps become not_run)
- codex-plan r1 F3 the Forbidden pattern accepted a quoted RBAC text => fixed (step 1, RBAC shape only, webhook test)
- codex-plan r1 F4 the RBAC escalation refusal is multi-line => fixed (step 1; checked in the upstream source and against a local fake API)
- codex-plan r1 F5 discovery dropped independent manifests => fixed (step 2, only chart files left out; the root kustomization stays a spec risk)
- codex-plan r1 F6 a kustomization in chart templates got a step => fixed (step 2)
- codex-plan r1 F7 kustomizations naming each other were both dropped => fixed (step 2)
- codex-plan r1 F8 the build Job ran before the plain files were copied => fixed (step 3)
- codex-plan r1 F9 a cut log with a known answer could become not_run => fixed (step 1, returncode None)
- codex-plan r1 F10 discovery could read a link out of the checkout => fixed (step 2)
- codex-plan r1 F11 a failed kustomize build went through the classifier => fixed (step 3, returncode None)
- codex-plan r1 F12 a first server error stops kubectl create before later objects => rejected: not true for kubectl 1.37.4 against a local fake API

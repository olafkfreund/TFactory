---
status: approved
issue: 2015
intent: intent/2026-12-30-2015-dry-run-layouts.md
---

# Spec: the server dry run accepts valid manifests of common layouts

## Design

**Which files are manifests** (`agents/deploy_lane.py`, `_discover_deploy_files`):

- `kustomization.yaml`, `kustomization.yml` and `Kustomization` are found.
- A kustomization that another one uses (`resources`, `bases`, `components`) is left out, and so is a
  `kind: Component`. The others are built. Kustomizations that only name each other are all built, so the
  cycle is reported.
- Other YAML below a folder with a kustomization is left out: the build covers it.
- Below a folder with a `Chart.yaml`, only chart files are left out: YAML in `templates`, `crds`, `charts`
  and `ci` (kustomizations too), and `values*.yaml` beside `Chart.yaml`. Other manifests of the repository
  stay. `Chart.yaml` and `values.yaml` stay for the Helm step.

**Which steps** (`tools/runners/deploy_runner.py`, `plan_deploy_steps`): one
`kubectl create --dry-run=server -f ...` for the plain manifests, and one
`kubectl create --dry-run=server -k ./<folder>` for each kustomization. No `-f .` fallback.

**In a Job** (`agents/nix_env.py`): the Job with the account cannot build a folder, because it holds only
manifests. So a first Job without an account, in the checkout, runs `kubectl kustomize ./<folder> -o
.tf_deploy/built-<n>.yaml`. The dry-run Job gets the built files and checks them with `-f`. A failed build is
the result of that step (`failed`); a lost build Job is `not_run`. The plain manifests are copied for the
dry run before the build Job runs.

**Verdict** (`deploy_runner.py`): a failed kubectl step becomes `not_run` only when every error line of its
output is a known answer of the test cluster, and its real exit marker was read exactly once. Success lines,
`Warning:` lines and `ensure CRDs are installed first` are not error lines. Any other line keeps it
`failed`. A failed build is never classified. The answers, matched as whole lines:

| Answer | Line |
|---|---|
| exists | `Error from server (AlreadyExists): ` |
| forbidden by RBAC | `Error from server (Forbidden): ... is forbidden: User "x" cannot create resource ...` |
| RBAC escalation | `... is forbidden: user "x" (groups=[...]) is attempting to grant RBAC permissions not currently held:` and the rule lines after it |
| namespace | `the namespace from the provided object "x" does not match the namespace "y".` or `namespaces "x" not found` |
| unknown kind | `resource mapping not found ... no matches for kind "K" in version "G/v"`, only for a CRD group |
| not reachable | `error validating "f": ... failed to download openapi: Get "...": dial tcp ...`, `Unable to connect to the server: ` or `The connection to the server ` |

A CRD group has a dot and is not one of the built-in `*.k8s.io` groups. So a wrong kind in `v1`, `apps/v1`
or `networking.k8s.io/v1` stays `failed`. The job script sends stderr to stdout per step, so the lines stay
inside the step's markers.

There can now be several kubectl steps. When one of them is `not_run`, the passed ones are `not_run` too,
so VAL-2 never passes on a part of the manifests (as with today's single step).

The step result carries the reason. The level reasons of the verification block are built as before.

## Alternatives rejected

- Build the folder in the Job with the account: it would need the checkout (#2014), and a kustomization can
  name other files and remote addresses.
- One Job for build and check with a copy of only the needed files: TFactory would have to follow every file
  reference of Kustomize.
- Build each kustomization, also used bases: a base that only an overlay completes would fail.
- Search the whole output for words like "forbidden": a rejection quotes values of the manifest.
- Admission refusals (quota, PodSecurity, webhooks) as `not_run`: they can be about the manifest. They stay
  `failed`.
- Make VAL-2 `not_run` when kubectl is `not_run` but `tofu plan` passed: then turning the setting on would
  hold more changes than leaving it off.

## Risks

- A manifest beside a kustomization that the kustomization does not name is no longer checked.
- A `RoleBinding` to a `Role` of the same repository may get `roles... not found`, because a dry run stores
  nothing. It stays `failed` unless the manager's run shows it and the owner widens the list.
- A kustomization at the root leaves out every manifest below it that it does not name.
- The answer texts are from kubectl 1.37. A changed text means `failed`, as today.
- VAL-2 can still be `passed` through `tofu plan` while kubectl is `not_run`, as it can today with the
  setting off.
- A third Job when a kustomization is there.
- Still `failed`: a kustomization with `helmCharts`, or with a remote base the Job cannot fetch.

## Verification

- O1: tests of discovery, planning and the build Job; the manager's run in the cluster.
- O2: tests of discovery and planning.
- O3: tests with the answer lines; the manager runs the seven inputs of the issue, and a `Role` with more
  rights than the account, with the dry-run account before the merge (a dry run creates nothing) and puts the real lines into the tests.
- O4: tests with a rejection alone and mixed with an answer; the same cluster run with one mixed input.

---
status: approved
issue: 2015
author: olafkfreund
---

# Intent: the server dry run accepts valid manifests of common layouts

## Problem

The deploy lane gives every manifest of the repository to `kubectl create --dry-run=server`, and any error
makes the step `failed`. In today's code:

- A Kustomize folder is not built: `kustomization.yaml` and the patches go to `-f` as they are. A folder with
  `kustomization.yml` gets no dry run at all.
- A Helm chart without manifests gets `kubectl create -f .`, and chart files under `k8s/` go to `-f`.
- An answer about the test cluster (other namespace, forbidden, exists, CRD not installed) is `failed`.

So `TFACTORY_DEPLOY_DRYRUN_SA` stays off (#1920): a good change could be held.

## Proposed outcome

- **O1.** A Kustomize folder is built and its result is checked. Patches and used bases are not checked on
  their own.
- **O2.** Helm chart files get no kubectl step. A repository with only a chart has none.
- **O3.** An answer about the test cluster (namespace, forbidden, exists, unknown kind, not reachable) is
  `not_run`, with that answer as the reason.
- **O4.** A rejected manifest is `failed`, also when the same run has answers of the kind in O3.

## Affected users and systems

The deploy lane of verify runs. The live install does not change: the setting stays off.

## Constraints

- Never turn a real rejection into `not_run`. In doubt the step is `failed`.
- The Job with the service account still holds only the manifests (#2014).
- No new dependency. Nothing is applied.

## Open questions

None.

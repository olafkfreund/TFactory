---
status: approved
issue: 2011
tiers:
  1: "light - one pattern and its tests, with an existing check"
reviewers:
  - agy (diff)   # the implementer's blind spots
files:
  - plan/2026-12-28-2011-k8s-dry-run-pattern.md
  - apps/backend/tools/runners/deploy_runner.py
  - tests/test_deploy_runner.py
  - CHANGELOG.md
dependencies: []
---

# Plan: manifests directly in k8s/ get the server dry run

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Why

The deploy lane finds `k8s/deploy.yaml` but plans no kubectl dry run for it. The pattern `k8s/**/*.yaml`
is matched with `fnmatch`, where `**` is not special, so it needs a second folder level. Seen in the
live trial for #1920.

## Proposed outcome

- **O1.** A `.yaml` or `.yml` file at any depth below a `k8s` folder gets the dry run.
- **O2.** Other YAML files still get none.

## Design

`_K8S_GLOBS` uses `*/k8s/*.yaml` and `*/k8s/*.yml`. `*` crosses folders in `fnmatch`, and `_matches` also
tries the path with a leading `/`, so this covers `k8s/` at the top. It is the same rule as
`_discover_deploy_files`, which feeds the list.

Verify Jobs run no kubectl step until `TFACTORY_DEPLOY_DRYRUN_SA` reaches them (#1920), so nothing
changes on the live install yet.

Rejected: another matcher for all patterns, because the others work.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 any depth | `test_manifest_below_k8s_gets_the_dry_run` | pre-merge |
| O2 other YAML | `test_other_yaml_gets_no_dry_run` | pre-merge |

## Steps

1. `deploy_runner.py`, `tests/test_deploy_runner.py`, CHANGELOG → verify by `pytest tests/test_deploy_runner.py`
   Deps: none
   Traps: a Kustomization is also matched, as before.
   Skills: none

## Tests

Every root test that names the deploy lane.

## Rollback

Revert the commit.

## Deviations

- After the diff review the trivy scan also starts for `.yml` files below `k8s`. Unlike the dry run this
  scan already runs in verify Jobs, so a repository with only `.yml` manifests now gets it there.

## Evidence

- 1 red: `pytest tests/test_deploy_runner.py` without the fix → 3 failed, 22 passed
- 1: `pytest tests/test_deploy_runner.py` → 25 passed
- 1: `pytest` over the eight root test files that name the deploy lane or its dispatch → 235 passed
- O1: `test_manifest_below_k8s_gets_the_dry_run` → 5 passed
- O2: `test_other_yaml_gets_no_dry_run` → 3 passed
- 1 red: `pytest tests/test_deploy_runner.py` without the trivy pattern → 1 failed, 24 passed

## Review triage

- agy-diff r1: 1 finding
- agy-diff r1 F1 low trivy does not start for a `.yml` file below k8s => fixed (apps/backend/tools/runners/deploy_runner.py)

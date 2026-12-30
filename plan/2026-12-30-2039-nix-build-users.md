---
status: approved
issue: 2039
tiers:
  1: "standard - one setting on the job, tried in the runner image"
reviewers:
  - codex (diff)   # the implementer's blind spots
files:
  - plan/2026-12-30-2039-nix-build-users.md
  - CHANGELOG.md
  - apps/backend/tools/runners/kube_sandbox.py
  - tests/test_kube_sandbox.py
dependencies: []
---

# Plan: a Nix build on the node cannot kill a test job

## Why

Before a build, Nix kills every process of its build user. The runner image and the node
share user 30001, so a Nix build on the node can end a build in a test job with "builder
failed due to signal 9". That looked like too little memory, and the job got 8Gi.

## Proposed outcome

- **O1.** Nix in a test job builds as the container's own root, with and without a GitHub token.

## Design

`NIX_CONFIG` of the job always has `build-users-group =`; the token is a second line of the
same variable, because a second variable of that name would replace the first. The job
already runs as root without a Nix sandbox, so a build gets no new rights. AIFactory
2618 sets the same.

Rejected: other user numbers in the image (a new image for every job, and another
container of the same image would still clash if it shares the processes); less memory at
the same time (nobody measured the largest project).

Risk: a package that refuses to build as root. The cache serves nearly all packages.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 no build user in a test job | tests/test_kube_sandbox.py, and two builds at once in the runner image | pre-merge |

## Steps

1. `apps/backend/tools/runners/kube_sandbox.py` `build_job_manifest`: set `NIX_CONFIG` → verify by `pytest tests/test_kube_sandbox.py`
   Deps: none
   Traps: the token entry must stay before `NIX_CONFIG`; keep the capabilities
   Skills: none

## Tests

The test file above and every test that builds the job, then the full suite in CI.

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

- 1: `pytest` of all tests that use the job builder, then `tests/test_kube_sandbox.py` again → 431 passed and the 4 that pin the old manifest, then 42 passed
- 1: `nix config show` in `factory-runner-nix:sha-47900d1` with both lines set → no build users, the token setting is read
- O1: a 30 s uncached build in the image while a second one starts in the same process space → signal 9 with build users, both finish without

## Review triage

- codex-diff r1: 2 findings
- codex-diff r1 F1 [blocker] root builders can write a shared Nix store => rejected: the lane already runs the app's code as root with the same store mounted, so a build gets no new access
- codex-diff r1 F2 [blocker] the two-build check is not recorded => fixed (this change)

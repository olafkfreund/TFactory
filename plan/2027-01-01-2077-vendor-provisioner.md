---
status: approved
issue: 2077
tiers:
  1: "standard — byte copy of the shared generator, existing tests"
  2: "standard — one test of the refusal, maybe a small fix in the caller"
  3: "light — changelog line"
reviewers:
  - codex (diff)
files:
  - .github/workflows/verification-core-drift.yml
  - plan/2027-01-01-2077-vendor-provisioner.md
  - apps/backend/tools/runners/nix_provisioner.py
  - apps/backend/agents/nix_env.py  # only if the refusal is not reported
  - apps/backend/agents/evaluator.py  # same
  - tests/test_nix_env.py
  - CHANGELOG.md
dependencies: []
---

# Plan: take over the shared Nix environment file

## Why

`apps/backend/tools/runners/nix_provisioner.py` is behind the hub. Rust
environments lack OpenSSL and pkg-config (Factory #4102), and a Python 3.11
environment asks `uv` to download an interpreter that cannot start in the runner
image (Factory #4106).

## Proposed outcome

- **O1.** The file is byte-identical to the hub's `scripts/nix_provisioner.py`.
- **O2.** TFactory's environment tests pass with it.
- **O3.** A contract that asks for an unsupported Python version ends the lane with
  the message naming the supported versions; the run does not crash or hang.

## Design

Copy the file from hub main (`5e2c402b`); no local edits. No TFactory test pins
the old output (tried in a scratch copy: 1453 passed, 1 skipped over 49 files),
so no test changes. The copy also brings the committed flake (#4091).

What changes for TFactory:

- A contract with `toolchain.python` 3.9, 3.10 or 3.15 now raises
  `ProvisionError` from `materialize_flake` (`agents/nix_env.py:3585`). Nothing
  here catches it, so the lane errors with the message naming 3.11 to 3.14.
  A host with a dynamic loader could download such a version until now.
- 3.11 comes from the pin, with its libraries in `.factory-venv`.
- A patch pin runs the pinned patch and is logged. Putting
  `python_version_note` into TFactory's reports is not part of this issue.

Rejected: a local edit to keep the download path (breaks the byte-identical rule).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 byte-identical | `cmp` with hub main | pre-merge |
| O2 tests pass | the environment test files | pre-merge |
| O3 refused version is reported | a test through the lane, not only `materialize_flake` | pre-merge |

## Steps

1. Copy hub `scripts/nix_provisioner.py` to `apps/backend/tools/runners/nix_provisioner.py` -> verify by `cmp` and `pytest tests/test_nix_provisioner.py tests/test_nix_env.py tests/test_nix_env_services.py`
   Deps: none
   Traps: byte-identical; do not format it.
   Skills: none
2. Add a test in `tests/test_nix_env.py` that runs a Python lane with `toolchain.python` 3.9: the lane ends as an error with the message, other lanes still run. Fix the caller only if it does not -> verify by that test.
   Deps: 1
   Traps: none
   Skills: none
3. `CHANGELOG.md` line under Unreleased.
   Deps: 1
   Traps: none
   Skills: none

## Tests

Every test file naming the generator or its callers, then the ratchet lint and ruff.

## Rollback

Revert the commit.

## Deviations

- The refusal was not reported, so `agents/evaluator.py` changed: the pytest lane no longer
  falls back to the host or docker runner on `ProvisionError`, and the batched path hands it
  to the per-lane primitives. `nix_env.py` is unchanged.
- Review round 1: `agents/nix_env.py` changed after all. The browser run writes the refusal to its not-run file, so the
  browser results read it before any earlier evidence or fallback; the saved verdict quotes the runner's message.

## Evidence

- 1: `cmp` with hub main 5e2c402b → identical
- 2 red: `pytest tests/test_nix_env.py -k refused_python` → 1 failed, ProvisionError out of `_build_signal_bundle`
- 2: `pytest <85 environment and evaluator test files>` → 2261 passed, 1 skipped
- 3: CHANGELOG.md
- O1: `cmp` with hub main → identical
- O2: `pytest <85 environment and evaluator test files>` → 2261 passed, 1 skipped
- O3: `pytest tests/test_nix_env.py -k refused_python` → 1 passed
- 2 red: `pytest tests/test_nix_env.py -k refused` → 3 failed, 2 passed before the review fixes
- O3: `pytest tests/test_nix_env.py -k refused` → 5 passed

## Review triage

- codex-diff r1: 2 findings
- codex-diff r1 F1 [blocker] a refused browser lane read earlier evidence or fell back to another runner => fixed (apps/backend/agents/nix_env.py)
- codex-diff r1 F2 the saved verdict did not name the reason => fixed (apps/backend/agents/evaluator.py)

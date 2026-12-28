---
status: approved
issue: 1988
intent: intent/2026-12-28-1988-pack-and-typed-numbers.md
---

# Spec: a verify started from the portal runs again, and Java numbers count

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

- **Guard.** `fs_guard._refused` lets a `.git` write pass when the *real* path is below the
  temporary folder in a folder named `tf-pack-…` or `tf-restore-…`. The server makes these two itself
  (`verify_workspace.py`) with a random name and access for its own user only. The real path decides,
  so a link inside such a folder that leads to a project is still refused.
- **Numbers.** Before it collects numbers, `_stripped_code_values` removes digit separators
  (`1_300`) and type suffixes (`L`, `f`, `m`, `n`, `u32` …). Only code is read this way; the
  criterion text is not.

## Alternatives rejected

- Limit the `.git` ban to registered projects: loosens it for every other folder on the host.
- Run packing outside the request's guard: a wider hole, because it also reads project files there.
- Pack without `.git`: the Job needs it to know the commit.

## Risks

A process of the same user could make a folder with such a name. It could write to `.git` directly anyway.
A test that holds the right number only in a string such as `"5d"` now counts; the check already accepts numbers in strings.

## Verification

- O1: `tests/test_verify_workspace.py` packs and unpacks with the guard on; one real run after the release
- O2: the same file, three refused paths
- O3: `tests/test_criterion_literals.py`, nine notations and five that must not count

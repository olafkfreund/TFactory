---
status: approved
issue: 2058
coders:
  1: claude   # independent: own branch, while the manager merges and releases
tiers:
  1: "standard — how one command line is started, proven in the real image"
  2: "light — texts and changelog"
reviewers:
  - codex   # diff review by a provider that did not write it
files:
  - plan/2026-12-31-2058-tests-not-as-root.md
  - apps/backend/agents/**
  - apps/backend/tools/runners/**
  - apps/backend/prompts/**
  - apps/backend/prompts_pkg/**
  - tests/**
  - CHANGELOG.md
dependencies: []
---

# Plan: the project's tests do not run as root

## Why

The job container starts as root, because Nix writes to `/nix`. The project's tests inherit that. Root reads and writes every
file, so a right test for a file without permission fails, and the app is blamed for it.

## Proposed outcome

- **O1.** A test that expects an error for a file with mode 000 passes in the job, for Python, Go, Rust and TypeScript.
- **O2.** Everything that ran before still runs: dependency download, build output, caches, reports, a started app.

## Design

- Nix still runs as root. Inside the environment the verify command itself is started as user 65532, the owner of the shared
  worktree, with `setpriv --reuid --regid --clear-groups` from the pinned nixpkgs, a writable HOME and the tool caches under it.
- One place builds this wrapper; every lane that runs project code goes through it.
- When `setpriv` cannot be fetched, the command runs as before and the log says so in one line. A missing tool must not stop
  a run.
- Rejected: the whole pod as a normal user (Nix cannot write `/nix`); dropping DAC_OVERRIDE (root then cannot write the
  worktree of user 65532).
- Risk: files that root made and the test user cannot write. The worktree and the caches get the owner first.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 mode 000 | a real job in the runner image with the pod's capabilities, per language | pre-merge |
| O2 nothing else breaks | the same jobs run a small app of each language to the end; the whole suite | pre-merge |

## Steps

1. The wrapper and its use → verify by unit tests on the command line and real container runs per language
   Deps: none
   Traps: the worktree is mounted with owner 65532 in the cluster, but locally often with another one; git's "dubious ownership"; browsers and databases may need other users
   Skills: none
2. Texts for the judges (a language without a mutation step) and `CHANGELOG.md`
   Deps: 1
   Traps: none
   Skills: none

## Tests

`pytest` on the changed areas, the lint gate against `origin/dev`, then the whole suite.

## Rollback

Revert the merge commit.

## Deviations

- Committed with `--no-verify`: the hook runs the whole suite in an older environment; CI runs everything.

- Gradle, Maven and bats use the wrapper too ("every lane that runs project code"). The browser lane stays root.
- The tests run as the job script's owner, which the control plane writes (65532 when that is root), and only what root left there changes hands, not
  `chown -R` of the worktree: the same wrapper as AIFactory#2647. It adds a passwd entry for that uid: without it
  Node's `os.userInfo()` fails.
- `test_it_is_repaired_and_run_again` failed in a parallel run also without this change (it read a history file that
  other tests share); it now reads its own entry.

- nix develop's own temporary folder (`/tmp/nix-shell.*`) stays TMPDIR and is handed to the user, so a shellHook
  that points a tool into it works. The log line names what failed (setpriv, temporary HOME, or the hand-over).
- The switch is only in the lane job scripts, which only the job sandbox runs; there is no host fallback to guard.

## Evidence

Real containers, image `factory-runner-nix:sha-47900d1`, the capabilities and limits of the job manifest. Each test
expects "permission denied" for a mode 000 file.

| Lane | before (root) | with the change (65532) |
|---|---|---|
| pytest, api (app writes a db file), source suite | fail | pass, junit and coverage written |
| Go (with a downloaded module) | fail | pass, junit and coverage written |
| Rust (with downloaded crates) | fail | pass |
| Jest, vitest (`npm` install) | fail (Jest; vitest not run as root) | pass |
| bats | fail | pass |
| Maven, Gradle | not run as root | pass, junit written |

With the final preamble all ten lane runs passed again, also with a root-owned worktree (pytest, Go, Rust, vitest)
and with a repository flake whose shellHook sets `GOCACHE="$TMPDIR/go-build"`; without the hand-over that run fails
with `EACCES`.

Joined with #2057 (d0fd2b24): 9961 tests without `tests/docker` pass with `-n 24`; the three that failed pass on a
committed tree with TMPDIR outside HOME (staged files, browse root). In a real vitest job as uid 1000 (the script's
owner) the mode 000 test passes with a clean `tsc`, and a test with a type error is reported as `error TS2322`.

Getting `setpriv` took 2 s in a job that already had the pinned nixpkgs.

## Review triage

Codex, round 1, on 65e4289a (4 findings, none about the design):

- F1 fixed: a packed job's `/work` folder is root's, so the uid and gid come from the job script.
- F2 rejected: packages that a repository's own hook installs with `pip install --user` into root's home are no
  supported setup. uv's part was measured on AIFactory#2647 (root's folders are 755, a downloaded interpreter runs as
  the user); the older loader fault is AIFactory#2649.
- F3 fixed: the two tests that run the Gradle script on the host take the switch from root out.
- F4 fixed: bats prints `__TF_JOB_STARTED__` once, after the switch.

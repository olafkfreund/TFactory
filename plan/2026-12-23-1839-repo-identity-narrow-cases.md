---
status: approved
issue: 1839
spec: spec/2026-12-23-1839-repo-identity-narrow-cases.md
tiers:
  1: "heavy — security: decides which repository two URLs name"
  2: "heavy — security and deployment: the identity value a verify Job checks against"
  3: "heavy — security: order of the fail-closed gate on the merge route"
  4: "light — changelog entry"
reviewers:
  - agy (plan) # the steps are heavy
  - agy (diff) # a provider other than the implementer
files:
  - apps/backend/agents/source_identity.py
  - apps/backend/agents/verify_dispatch.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - tests/test_source_identity_narrow.py
  - CHANGELOG.md
  - intent/2026-12-23-1839-repo-identity-narrow-cases.md
  - spec/2026-12-23-1839-repo-identity-narrow-cases.md
  - plan/2026-12-23-1839-repo-identity-narrow-cases.md
dependencies: []
---

# Plan: four narrow cases of the repository identity check

TFactory, branch `fix/1839-origin-check` off `origin/dev`; the PR targets `dev`
and says `Closes #1839`. Lines read at `33f28ef9`. No `coders:`. A tried patch
of all four steps passed 618 tests; the steps below are the whole of it.

## Decisions carried from the spec

Decided by the manager on the owner's pre-approval of 2026-12-23.

- **D1** A host containing `:` (IPv6) keeps `[...]`, with or without a port.
- **D2** A `://` URL is accepted only for exactly (lower case) `https`, `http`,
  `ssh`, `git`, `git+ssh`, `ssh+git` or `file`, and all but `file` need a host.
  `name::address` is refused. A bracket before the first colon of
  an scp form must hold an IPv6 address: `[user@][IPv6]:path` gives
  `[IPv6]/path`, like its `ssh://` form. Any other bracketed host is refused,
  because git can read a port in it (`[git@h:2222]:g/p` opens port 2222).
  Other scp forms and local paths are unchanged.
- **D3** Only the manifest value is escaped (`$` to `$$`). `job_env` and
  `VerifyJobConfig.source_identity` stay raw.
- **D4** Identity is checked before verdicts are read. A missing spec is still 404.
- No migration: an old record with an IPv6 origin is refused at push until the
  task is ingested again. Every unclear case is refused.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 An IPv6 origin keeps its brackets | IPv6 rows of `test_origin_forms` | pre-merge |
| O2 An unknown transport or remote helper is refused, working forms stay | `test_origin_forms` | pre-merge |
| O3 A verify Job sees the branch name as recorded | `test_a_variable_reference_in_a_branch_reaches_the_job_unchanged` | pre-merge |
| O4 A mismatched task's merge answers 409 whatever its verdicts say | `test_merge_reports_identity_mismatch_before_verdicts` | pre-merge |

## Steps

Each step: add its tests to `tests/test_source_identity_narrow.py` first, see them fail, then change the code.
Traps for all: run tests with a temporary `HOME`; never contact a cluster;
`ruff check` already reports one I001 in `tfactory_tasks.py` on `dev`, leave it.

1. `apps/backend/agents/source_identity.py:40-112` (cases 1 and 2):
   - Beside `_SCP_RE` add
     `_TRANSPORTS = ("https", "http", "ssh", "git", "git+ssh", "ssh+git")` and
     `_HELPER_RE = re.compile(r"^[^/:\[]+::")`, plus `_BRACKETED_RE` (a bracket
     before the first colon and slash) and `_SCP6_RE` (`[user@][ipv6]:path`).
   - In `normalize_remote`, also return `None` when `_HELPER_RE.match(text)`;
     delete `scheme = scheme.lower()`; in the `elif sep:` branch (after `file`)
     return `None` when `scheme not in _TRANSPORTS`, and when `parts.hostname`
     is empty; before the `_SCP_RE` branch,
     a `_BRACKETED_RE` match returns `None` unless `_SCP6_RE` matches with an
     address `ipaddress.IPv6Address` accepts; after reading `hostname`,
     wrap it in `[...]` when it contains `:`, before the port is added.
   - Test: `test_origin_forms`, with these rows. IPv6:
     `ssh://git@[2001:db8::1]:2222/g/p.git`, `ssh://git@[2001:db8::1:2222]/g/p`,
     `https://[2001:DB8::1]:443/g/p`, `git://[::1]:9418/g/p`. Refused:
     `ftp://`, `ftps://`, `rsync://`, `foo://`, `HTTPS://`, `FILE:///`, `://`,
     `ext::sh -c anything`, `hg::https://...`, `foo::github.com/...`,
     `my_helper::...`, `user@host::...`,
     `https:///srv/repo`, `ssh:///srv/repo`, and bracketed hosts that are not
     an IPv6 address (six rows, such as `[git@host:2222]:g/p`). The scheme rows
     carry a host and path. `git@[2001:DB8::1]:g/p` gives `[2001:db8::1]/g/p`. Still
     working: `https`, `http` with port, `ssh`, `git+ssh`, `ssh+git`, `git`,
     `ssh` IPv4 with port, scp with and without user, `::` or a bracket
     inside an scp path or a local path, `file:///`, local path.
   → verify by `pytest tests/test_source_identity_narrow.py tests/test_source_identity.py tests/test_git_writer.py`
   The new file puts `apps/web-server` on `sys.path` itself, as
   `tests/test_tfactory_routes_tasks.py` does, so it goes red and green alone.
   Deps: none
2. `apps/backend/agents/verify_dispatch.py:803` (case 3): the value becomes
   `cfg.source_identity.replace("$", "$$")`, with a one-line comment that
   Kubernetes expands `$(NAME)` and reads `$$` as `$`. Test: record a branch
   `feat/$(JOB_ID)-$(FACTORY_SERVICE)-$(NOPE)-$$(JOB_ID)-$`, build the manifest,
   expand its `env` values by the Kubernetes rule in order, assert the result
   equals `job_env`, then set it in the environment and run `check` and `load`.
   → verify by `pytest tests/test_source_identity_narrow.py tests/test_verify_dispatch.py tests/test_verify_workspace.py`
   Deps: none
3. `apps/web-server/server/routes/tfactory_tasks.py`, `merge_accepted_tests`
   (line 1169 on) (case 4): move the `source_identity` import and the
   `check` / 409 block from below the "no accepted tests" 400 to directly after
   the `spec_dir is None` 404. `load` stays where it is. Test: a mismatched
   `source.json` with no `verdicts.json`, and with only a `reject` verdict; both
   must raise 409 `identity_mismatch: branch`.
   → verify by `pytest tests/test_source_identity_narrow.py tests/test_tfactory_routes_tasks.py tests/test_bare_task_id.py`
   Deps: none
4. `CHANGELOG.md`, `## Unreleased` / `### Security`, one bullet after the
   `(#1825)` one (line 15):
   "Four narrow cases of that check: an IPv6 origin keeps its brackets, so a
  port cannot read as part of the address; an origin with a transport other
  than `http`, `https`, `ssh`, `git`, `git+ssh`, `ssh+git` or `file` (lower
  case), a network URL with no host, or one with a `name::address` remote helper, is refused, as
  is an scp form with a bracketed host that is not an IPv6 address; a branch name holding a Kubernetes
  variable reference reaches the verify Job unchanged; and the merge route
  reports an identity mismatch (409) before any verdict error. A task whose
  recorded origin is an IPv6 URL is not pushed to until ingested again; one
  with a refused form needs its clone URL changed first. (#1839)"
   → verify by `grep -n '(#1839)' CHANGELOG.md`
   Deps: 1, 2, 3

## Tests

`pytest tests/test_source_identity_narrow.py tests/test_source_identity.py tests/test_verify_dispatch.py
tests/test_verify_workspace.py tests/test_tfactory_routes_tasks.py
tests/test_bare_task_id.py tests/test_git_writer.py tests/test_task_lock.py
tests/test_pfactory_run.py tests/test_project_clone_pod_token.py
tests/test_git_metadata_baseline.py` passes. On the old code the new file, run alone, has
27 failures and 16 passes; the two merge tests fail on 400 and 404 instead of 409.

## Rollback

Revert the PR. No data or record format changes. A task ingested after the
merge with an IPv6 origin records the bracketed form and would need ingesting
again after a revert.

## Deviations

- Step 1: the IPv6 scp rule is a small helper, `_ipv6_scp`, and three refusals
  of the `://` branch share one `if`. The lint ratchet limits branches and
  returns per function. The rules are the approved ones.

## Evidence

- 1 red: `pytest tests/test_source_identity_narrow.py` on the old code → 27 failed, 16 passed
- 1: `pytest tests/test_source_identity_narrow.py tests/test_source_identity.py` → 150 passed
- 1: `git ls-remote '[git@h.x:2222]:g/p'` with a fake ssh → git connects to port 2222, so the refusal is right
- 2 red: the Kubernetes test, in the run on the old code above → failed
- 2: `pytest tests/test_source_identity_narrow.py tests/test_verify_dispatch.py` → passed
- 3 red: the two merge-order tests, in the run on the old code above → failed with 400 and 404
- 3: `pytest tests/test_source_identity_narrow.py tests/test_tfactory_routes_tasks.py` → passed
- 4: CHANGELOG.md
- O1: `pytest tests/test_source_identity_narrow.py -k test_origin_forms` → passed
- O2: `pytest tests/test_source_identity_narrow.py -k test_origin_forms` → passed
- O3: `pytest tests/test_source_identity_narrow.py` → 43 passed
- O4: `pytest tests/test_source_identity_narrow.py` → 43 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 [blocker] balanced bracket forms compare equal to other repositories => fixed (ecfd54045c)
- agy-plan r1 F2 [blocker] remote helper names with other characters are let through => fixed (ecfd54045c)
- agy-plan r1 F3 the refused scheme rows need a host and path to fail first => fixed (ecfd54045c)
- agy-diff r1: 0 findings

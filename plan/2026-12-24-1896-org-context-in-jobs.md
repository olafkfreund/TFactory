---
status: approved
issue: 1896
tiers:
  1: "light — one name in an existing list, one small test, one document line"
reviewers:
  - agy (diff)
files:
  - plan/2026-12-24-1896-org-context-in-jobs.md
  - apps/backend/agents/verify_dispatch.py
  - tests/test_verify_dispatch.py
  - docs/environment-reference.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the org context setting reaches the Jobs (#1896)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Why

Agents run in Kubernetes Jobs. A Job only gets the environment names in
`_SDK_PASSTHROUGH_ENV`. `TFACTORY_ORG_CONTEXT` is not among them, so with the setting on in the Deployment the
sessions in a Job run without the org context pack, and nothing says so.

## Proposed outcome

- **O1.** A Job gets `TFACTORY_ORG_CONTEXT` when the control plane has it, and does not get it
  when it is unset.

## Design

One more name in `_SDK_PASSTHROUGH_ENV`, which `build_verify_job_manifest` already reads. The value is not a secret.
Rejected: forwarding every `TFACTORY_*` name, which would also hand over
control-plane settings.

Risk: a deployment that already has the setting on gets the pack in its Jobs from
the next release on. That is what the setting says it does.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A Job gets the setting only when it is set | `pytest tests/test_verify_dispatch.py -k org_context` | pre-merge |

## Steps

1. `apps/backend/agents/verify_dispatch.py`: add the name to `_SDK_PASSTHROUGH_ENV`; `tests/test_verify_dispatch.py`: the test; `docs/environment-reference.md`: say that Jobs get it;
   `CHANGELOG.md`: one line. → verify by `pytest tests/test_verify_dispatch.py -k org_context`
   Deps: none
   Traps: the pinned list of credentials in the same test file must not change.
   Skills: none

## Post-merge

1. Nothing to run. The setting is off by default.

## Tests

`pytest tests/test_verify_dispatch.py -k org_context`, then the whole test file.

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_verify_dispatch.py -k org_context` with the code of dev → 1 failed
- 1: c1e9a013
- 1: `pytest tests/test_verify_dispatch.py` → 165 passed
- O1: `pytest tests/test_verify_dispatch.py -k org_context` → 1 passed

## Review triage

- agy-diff r1: 1 finding
- agy-diff r1 F1 low docs/environment-reference.md:369: "Verify Jobs get the setting too." is appended to the `Read in` column (`| `core/client.py` Verify Jobs get the setting too. |`) in => fixed (e005d47fce)

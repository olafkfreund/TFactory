---
status: approved
issue: 1839
intent: intent/2026-12-23-1839-repo-identity-narrow-cases.md
---

# Spec: four narrow cases of the repository identity check

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

- **D1** `normalize_remote` (`apps/backend/agents/source_identity.py`) puts
  `[...]` back around a host that contains `:`, with or without a port.
- **D2** It returns `None` (refused) for a `://` URL whose scheme is not exactly
  one of `https`, `http`, `ssh`, `git`, `git+ssh`, `ssh+git`, `file`, and for
  any form with `::` right after its first part (`name::address`), which git
  hands to a remote helper. A URL other than `file` with no host is refused
  (git reads one from `https:///host/p`). A bracket before the first colon of
  an scp form must hold an IPv6 address: `[user@][IPv6]:path` gives
  `[IPv6]/path`, like its `ssh://` form. Any other bracketed host is refused,
  because git can read a port in it (`[git@h:2222]:g/p` opens port 2222). Other scp
  forms and local paths are unchanged.
- **D3** `build_verify_job_manifest` writes the identity value with every `$`
  doubled. Kubernetes turns `$$` back into `$` and expands nothing else.
- **D4** `merge_accepted_tests` runs the identity check straight after it finds
  the spec directory, before it reads verdicts.

## Alternatives rejected

- A block list of bad transports: a new one would be let through.
- Lower-casing the scheme as today: git runs a helper named `SSH` for
  `SSH://`, so it does not open what the check compared.
- Passing the identity through a ConfigMap or Secret: more objects for a
  one-line escape.
- Accepting both the old and the new IPv6 form: the old form is the ambiguous one.
- Keeping balanced scp bracket forms as they are: `[git@h:2222]:g/p` compared
  equal to `git@h:2222]:g/p`, another port and path.
- Reading the port from `[user@host:port]:path`: a rare old form. Its owner can
  use `ssh://user@host:port/path`, which works.

## Risks

- A recorded origin that is an IPv6 URL changes form. Pushes for that task are
  refused until it is ingested again. No such origin is known.
- A registered clone URL in a refused form records no origin, so nothing is
  pushed until the URL is changed and the task ingested again. Git on Linux cannot clone the former today.
- Everything here fails closed. Rollback is a revert.

## Verification

`tests/test_source_identity_narrow.py`, red before and green after:

The new file runs alone.

- O1: the IPv6 rows of `test_origin_forms`.
- O2: the refused rows of `test_origin_forms`; its other rows keep the working forms.
- O3: `test_a_variable_reference_in_a_branch_reaches_the_job_unchanged`, which
  applies the Kubernetes expansion rule to the manifest and then runs the check
  on what the container would see. No cluster is contacted.
- O4: `test_merge_reports_identity_mismatch_before_verdicts`.

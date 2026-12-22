---
status: draft
issue: 1826
spec: spec/2026-12-22-1826-agent-credential-policy.md
tiers:
  1: "heavy — decides whether broker secrets reach an agent"
  2: "light — two documentation files, checked by the pre-commit hooks"
reviewers:
  - codex (plan) # Check the plan against the code before approval.
  - codex (diff) # Independent read of a secrets gate against this plan.
files:
  - apps/backend/tools/runners/sandbox_credentials.py
  - apps/backend/tfactory_secrets/broker.py
  - tests/test_secrets_broker.py
  - guides/credentials.md
  - CHANGELOG.md
  - intent/2026-12-22-1826-agent-credential-policy.md
  - spec/2026-12-22-1826-agent-credential-policy.md
  - plan/2026-12-22-1826-agent-credential-policy.md
dependencies: []
---

# Plan: the Jobs-lane credential policy covers the agent environment too

No `coders:`: the two steps are small and sequential and stay with the manager.

Branch `fix/1826-agent-credential-policy`, cut from
`origin/feat/1649-ci-native-verify-lane` (PR #1824, head `59e6fa81`), because
the gate it extends exists only there. While #1824 is open the PR is stacked on
that branch; it is retargeted to `dev` only after #1824 has merged. Merge the
base branch once before finishing; no rebase, no force push.

## Approved decisions (copied from the spec)

- D1. `inject_task_credentials` obeys the #1649 allowlist: a named credential
  (operator or project) only when its `ref` is listed, a cloud provider only
  when `cloud:<provider>` is listed. A withheld one is never resolved. Log its
  name only, never its ref or value.
- D2. `TFACTORY_CI_NATIVE_LANE=1` and no entry for the spec directory, or no
  spec directory: inject nothing. Planner and generator agents run before the
  policy is read, so "no entry" is not "no policy". Accepted cost: with lane and
  egress on, repositories without a policy get no broker credentials in the
  agent environment. Do not fetch the policy at client creation, and do not
  read `context/source.json` or any other workspace file to loosen this.
- D3. Lane off: behaviour unchanged.
- D4. The gate is read inside the existing `try`; if it raises, nothing is
  injected and agent creation continues.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 under a policy the agent gets only listed refs and providers | step 1 tests for denied operator ref, denied project ref, unlisted provider | pre-merge |
| O2 lane on and no grant known: no broker credentials | step 1 test with flag set, no entry and no spec directory | pre-merge |
| O3 lane off: unchanged | existing `inject_task_credentials` tests pass | pre-merge |
| O4 guide and CHANGELOG describe the behaviour | step 2 diff | pre-merge |

## Steps

1. Test first, then code.
   - `tests/test_secrets_broker.py`: add the tests listed under Tests, after
     `test_inject_task_credentials_never_raises` (line 202). Run them before
     the code change; the denied and no-grant cases must fail (record this as
     the `1 red` line).
   - `apps/backend/tools/runners/sandbox_credentials.py`, after `_allowed_refs`
     (lines 74-77):

     ```python
     def agent_allowed_refs(spec_dir: Path | str | None) -> frozenset[str] | None:
         """The Jobs allowlist for agent environments; ``None`` = unrestricted."""
         allowed = _allowed_refs(spec_dir)
         # Lane on and no grant known (planner, generator, no policy): nothing.
         if allowed is None and os.environ.get("TFACTORY_CI_NATIVE_LANE") == "1":
             return frozenset()
         return allowed
     ```

     Add it to `__all__` (lines 305-313) and change the comment at line 33 from
     "No entry = unrestricted" to say that agent environments get nothing
     without an entry while the lane is on.
   - `apps/backend/tfactory_secrets/broker.py`, `inject_task_credentials`
     (lines 276-313): inside the `try`, before the broker is used,
     `from tools.runners.sandbox_credentials import agent_allowed_refs` (lazy
     import: that module imports the broker lazily too) and
     `allowed = agent_allowed_refs(spec_dir)`. In the named loop, take
     `ref = entry.get("ref") if isinstance(entry, dict) else getattr(entry, "ref", None)`
     and, when `allowed is not None and ref not in allowed`, log
     `credential %r withheld from the agent by jobs lane policy` with the name
     and `continue`. In the provider loop, call `resolve_cloud(provider)` only
     when `allowed is None or f"cloud:{provider}" in allowed`. Add one sentence
     about the gate to the docstring.
   → verify by `pytest tests/test_secrets_broker.py tests/test_sandbox_credentials.py tests/test_resolve_test_target_credentials.py tests/test_ci_native_lane.py`
   Deps: none
   Traps: pass `spec_dir` to the gate as received, not `broker.spec_dir`, which
   is `resolve()`d and would miss the `abspath` key; `apply_to_env` stays after
   both loops; test values must be obvious fakes (gitleaks); public repo.
   Skills: none
2. `guides/credentials.md` lines 177-180: replace the paragraph
   "**Not limited: the agent's own environment.**" with one that says: the same
   refs and providers limit what `inject_task_credentials` adds to agent
   environments; with `TFACTORY_CI_NATIVE_LANE=1` an agent gets broker
   credentials only during a verify whose policy lists them, so planner and
   generator agents, and repositories without a policy, get none; values the
   backend process already has in its environment are not removed.
   `CHANGELOG.md` line 15: replace "the agent's own environment is not gated"
   with "the same policy limits broker credentials in agent environments, which
   get none while the lane is on and no policy grant is known", and add
   `, #1826` before the closing parenthesis.
   → verify by `pre-commit run --files guides/credentials.md CHANGELOG.md`
   Deps: 1
   Traps: keep the guide's wording general; no detail on how to get round the
   gate.
   Skills: none

## Post-merge

1. Nothing to deploy for this change alone. Close #1826 once it is on `dev`.

## Tests

New tests in `tests/test_secrets_broker.py`. They set
`TFACTORY_EGRESS_ENABLED=1`, use `env:` refs with values such as `fake-allowed`
and `fake-denied`, set the gate with `set_jobs_lane_policy` and remove it on
teardown with `set_jobs_lane_policy(spec_dir, None)`. The `cloud_config`
fixture gets an optional `credentials` mapping written next to `cloud`.

- `test_inject_task_credentials_withholds_denied_ref`: lane flag `1`; operator
  credentials `ok` (listed ref) and `no` (unlisted ref), a project
  `.tfactory.yml` (`version: 1`, `targets: []`, `egress`, one unlisted
  `credentials` entry) and a cloud `aws` entry with an unlisted provider.
  Policy lists only the `ok` ref. The environment equals exactly
  `{OK_VAR: "fake-allowed"}`, and a spy on `CredentialBroker.resolve_ref` sees
  only the listed ref.
- `test_inject_task_credentials_grants_listed_cloud`: policy `{"cloud:aws"}`
  yields the AWS variable and no named credential.
- `test_inject_task_credentials_lane_on_without_grant`: flag `1`, no entry;
  and `spec_dir=None`. The environment stays empty.
- `test_inject_task_credentials_empty_grant`: flag unset, entry with an empty
  set: the environment stays empty (an entry always binds).

The existing inject tests must delete `TFACTORY_CI_NATIVE_LANE`
(`monkeypatch.delenv(..., raising=False)`) so a developer's shell cannot change
their result.

Run, with a temporary `HOME` and at most 6 workers:

- `pytest tests/test_secrets_broker.py tests/test_sandbox_credentials.py tests/test_resolve_test_target_credentials.py tests/test_ci_native_lane.py tests/test_evaluator_test_creds.py tests/test_secrets_egress.py` → all pass
- the backend suite as CI runs it → no new failure against the base branch
- `ruff check`, `ruff format --check`, the lint ratchet and the CLI import
  guard → pass

## Rollback

Revert the merge commit. No data, schema or config changes. To get the earlier
behaviour without a revert, unset `TFACTORY_CI_NATIVE_LANE` (this also switches
the lane off).

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.

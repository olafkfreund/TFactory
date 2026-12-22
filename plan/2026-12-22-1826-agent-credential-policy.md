---
status: approved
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
  - tests/test_ci_native_lane.py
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
- D2. With `TFACTORY_CI_NATIVE_LANE=1` an agent gets only the grant its own
  evaluation obtained (a per-evaluation holder in a `ContextVar`, emptied when
  the evaluation ends so that tasks which copied the context lose it),
  intersected with the shared entry; anything else, including no spec directory and every client outside
  an evaluation (planner, generator, QA), gets nothing. A shared entry alone is
  not enough: an overlapping evaluation that found no policy can see another's.
  Accepted cost: with lane and egress on, repositories without a policy get no
  broker credentials in the agent environment. The sandbox resolvers do not
  change. Do not fetch the policy at client creation, and do not read
  `context/source.json` or any other workspace file to loosen this.
- D3. Lane off: behaviour unchanged.
- D4. The gate is read inside the existing `try`; if it raises, nothing is
  injected and agent creation continues.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 under a policy the agent gets only listed refs and providers | step 1 tests for denied operator ref, denied project ref, unlisted provider | pre-merge |
| O2 lane on: only the evaluation's own grant | step 1 tests for no grant, no spec directory, overlap in both orders and a client outside the evaluation | pre-merge |
| O3 lane off: unchanged | existing `inject_task_credentials` tests pass | pre-merge |
| O4 guide and CHANGELOG describe the behaviour | step 2 diff | pre-merge |

## Steps

1. Test first, then code.
   - `tests/test_secrets_broker.py`: add the tests listed under Tests, after
     `test_inject_task_credentials_never_raises` (line 202). Run them before
     the code change; the denied and no-grant cases must fail (record this as
     the `1 red` line).
   - `apps/backend/tools/runners/sandbox_credentials.py`:
     - next to the mapping (lines 32-36) add
       `_OWN_GRANT: ContextVar[dict[str, frozenset[str]] | None]` with
       `default=None` (import from `contextvars`), and change the line 33
       comment "No entry = unrestricted" to say it holds for the sandbox
       resolvers, not for agent environments with the lane on;
     - in `set_jobs_lane_policy` (lines 39-51), after computing `key`, write
       the evaluation's holder if there is one:
       `own = _OWN_GRANT.get()`; if `own is not None`: `own.pop(key, None)`
       and, when `refs is not None`, `own[key] = frozenset(refs)`. `refs` may
       be a one-shot iterable, so turn it into a frozenset once, first. The
       shared-mapping logic stays as it is;
     - in the `jobs_lane_evaluation` wrapper (lines 59-69): just before the
       `try`, `own: dict[str, frozenset[str]] = {}` and
       `token = _OWN_GRANT.set(own)`; first in `finally`, `own.clear()` then
       `_OWN_GRANT.reset(token)`. Both are needed: `clear` revokes the copies
       held by tasks created during the evaluation;
     - after `_allowed_refs` (lines 74-77):

     ```python
     def agent_allowed_refs(spec_dir: Path | str | None) -> frozenset[str] | None:
         """The Jobs allowlist for agent environments; ``None`` = unrestricted."""
         shared = _allowed_refs(spec_dir)
         if os.environ.get("TFACTORY_CI_NATIVE_LANE") != "1":
             return shared
         # Lane on: only what this evaluation was itself granted (#1826).
         holder = _OWN_GRANT.get()
         if holder is None or spec_dir is None or shared is None:
             return frozenset()
         return holder.get(os.path.abspath(spec_dir), frozenset()) & shared  # noqa: PTH100
     ```

     Add `agent_allowed_refs` to `__all__` (lines 305-313).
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
   - `tests/test_ci_native_lane.py`: add the hand-off test listed under Tests.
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
   credentials only inside a verify whose own policy lists them, so planner,
   generator and QA agents get none even for a repository with a policy, and
   repositories without a policy get none; values the backend process already
   has in its environment, and MCP server credentials, are not affected.
   In the next paragraph (lines 182-185) say that "The limit ends ..." is about
   the two sandbox resolvers; agent environments go back to getting nothing.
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
teardown with `set_jobs_lane_policy(spec_dir, None)`. With the lane flag on, a
grant counts only inside a `jobs_lane_evaluation`-decorated coroutine, so
those tests set the policy and inject inside one (run with `asyncio.run`). The
`cloud_config` fixture gets an optional `credentials` mapping written next to
`cloud`.

- `test_inject_task_credentials_withholds_denied_ref`: lane flag `1`; operator
  credentials `ok` (listed ref) and `no` (unlisted ref); a project
  `.tfactory.yml` (`version: 1`, `targets: []`, `egress`, `credentials` with
  `proj_ok` on a second listed ref and `proj_no` on an unlisted one, all refs
  distinct); a cloud `aws` entry with the provider unlisted. The policy lists
  the two `ok` refs. The environment equals exactly the two listed variables
  (`proj_ok` present proves the project file was loaded). Spies show
  `resolve_ref` saw only the listed refs and `resolve_cloud` was never called.
- `test_inject_task_credentials_grants_listed_cloud`: policy `{"cloud:aws"}`
  yields the AWS variable and no named credential; `resolve_cloud` is called
  for `aws` only.
- `test_inject_task_credentials_lane_on_without_grant`: flag `1`, no policy;
  and `spec_dir=None`. The environment stays empty.
- `test_inject_task_credentials_needs_own_grant`, parametrized over both start
  orders: two coroutines decorated with `jobs_lane_evaluation`, one setting a
  policy for the spec and one setting `None`, held with `asyncio.Event` so they
  overlap. Only the one with the policy gets the listed variable. While both
  run, an inject from the test's outer task gets nothing.
- `test_inject_task_credentials_grant_ends_with_evaluation`: the granting
  coroutine creates a child task that waits on an event, then returns while a
  second evaluation of the same spec (no policy) is still running, so the
  shared entry is still there. Before releasing the child, assert that
  `_allowed_refs(spec_dir)` still contains the listed ref, so the denial cannot
  pass because the shared entry went away. The child then injects and gets
  nothing.
- `test_inject_task_credentials_empty_grant`: flag unset, entry with an empty
  set: the environment stays empty.
- `test_inject_task_credentials_gate_error_injects_nothing`: a configured fake
  credential and `agent_allowed_refs` monkeypatched to raise: the given
  environment is returned unchanged and neither `resolve_ref` nor
  `resolve_cloud` is called.
- In `tests/test_ci_native_lane.py`,
  `test_evaluator_client_gets_only_listed_credentials`: use the `spec_dir`
  fixture and the fake GitHub as
  `test_overlapping_evaluation_never_lifts_the_restriction` does (wrap the real
  `maybe_run_ci_native_lane` to pass the mock transport; patch
  `repair_linked_worktree` and `halt_if_services_declared`), but not the
  `real_gate` fixture, which fakes the broker. Set
  `TFACTORY_EGRESS_ENABLED=1`, point `broker.CREDENTIALS_CONFIG_PATH` at a
  temporary operator config with one credential whose ref the policy lists and
  one it does not (reset the config cache before and after), and patch
  `core.client.ClaudeSDKClient` (capture `options`) and
  `core.client.require_auth_token` as `tests/test_remote_control_wiring.py`
  does. Patch `agents.evaluator._load_plan_or_fail` with a probe that calls
  `core.client.create_client(spec_dir, spec_dir,
  "claude-sonnet-4-5-20250929")` and returns `None`, so `run_evaluator` returns
  `False`. The captured `options.env` holds the listed variable and not the
  other.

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

- Planning: PR #1824's branch moved to `6e1a20c5` during the plan review and was
  merged into this branch after the approvals. It changes `ci_native_lane.py`
  (policy key and job-count checks) and appends tests to
  `tests/test_ci_native_lane.py`; `sandbox_credentials.py`, `broker.py` and the
  lines this plan cites are unchanged, so no step changes.
- Step 1: the hand-off test is parametrized over a granting, a missing and an
  unreadable policy, so both denial cases are proven from the real lane to the
  client.
- Step 1: the lazy import in `inject_task_credentials` carries
  `# noqa: PLC0415`, which the lint ratchet requires.
- Review fix: the formatter had split that import and left the `noqa` on the
  wrong line, so the ratchet failed (PLC0415 and RUF100); it is now on the
  `from` line. The ratchet entry under Evidence below predates the split.
- Base: #1824 was squash-merged into `dev` during the review fixes, so the PR
  was retargeted to `dev` and `origin/dev` merged with this branch's files kept
  (its tree equals `836dfcdb`, already merged here).
- CI: the runner exports an `AGENT_*` variable that reaches the agent
  environment, so the hand-off test now checks the two configured names only.
- Step 2: the end-of-file hook added the missing final newline to `CHANGELOG.md`.

## Evidence

Local, 2026-12-22, Python 3.12, temporary `HOME`.

- 1 red: `pytest tests/test_secrets_broker.py tests/test_ci_native_lane.py` before the code change → 10 failed (the new tests), 118 passed
- 1: the plan's six test files → 170 passed
- 1: `pytest tests/ -m "not slow" -n 6` → 7410 passed, 2 failed; both fail the same way on the base branch (`test_multi_arch_buildable`, no registry access; `test_never_returns_slash_tmp`, temporary `HOME`)
- 1: `pytest apps/web-server/tests/ -m "not slow" -n 6` → 577 passed, 1 xfailed
- 1: `ruff check apps/backend tests scripts`, `ruff format --check`, `scripts/ratchet_lint.py` against the base branch, CLI import guard → all pass
- 2: `pre-commit` hooks on commit → all passed

- Review fix: `pytest tests/test_secrets_broker.py tests/test_ci_native_lane.py -n 6` → 131 passed; with `& shared` removed → 1 failed (`[narrowed]`); with project and spec swapped at either hand-off → the `[listed]` case fails
- Review fix, after merging the base branch (`836dfcdb`): `pytest tests/ -m "not slow" -n 6` → 7465 passed, 3 failed; `pytest apps/web-server/tests/ -m "not slow" -n 6` → 556 passed, 21 failed, 1 xfailed. A clean checkout of the base branch fails the same 3 and 21 the same way (no registry access, local rmux, org-membership refusals here)
- Review fix: `ruff check`, `ruff format --check`, `scripts/ratchet_lint.py` (ruff and mypy) against the base branch, CLI import guard → pass; `pre-commit run` over the diff passes all hooks but `Python Tests`, which found no pytest in that shell (the suites were run directly)
- Review fix r2: `pytest tests/test_ci_native_lane.py` followed by a probe test → the token variable is not left set; with every restricted cloud grant denied while the lane flag is on → 1 failed, 130 passed (scratch copy)
- Review fix r2, after merging the base branch (`48a5d3e1`, frontend only): `pytest tests/ -m "not slow" -n 6` → 7466 passed, 2 failed (`test_multi_arch_buildable`, `test_never_returns_slash_tmp`, as recorded above); `pytest apps/web-server/tests/ -m "not slow" -n 6` → 556 passed, 21 failed, 1 xfailed, each of the 21 also failing on an exported copy of the base branch
- Review fix r2: `ruff check`, `ruff format --check`, `scripts/ratchet_lint.py` against the base branch, CLI import guard → pass
- Review fix r3, after merging the base branch (`6530b993`): `pytest tests/test_ci_native_lane.py tests/test_secrets_broker.py -n 6` with `AGENT_OK` and `AGENT_NO` exported → 131 passed; the plan's six test files → 171 passed; `pytest tests/ -m "not slow" -n 6` → 7507 passed, 2 failed (`test_multi_arch_buildable`, `test_never_returns_slash_tmp`, as recorded above); `pytest apps/web-server/tests/ -m "not slow" -n 6` → 618 passed, 1 xfailed
- Review fix r3: `ruff check`, `ruff format --check`, `scripts/ratchet_lint.py` against the base branch, CLI import guard → pass

## Review triage

- codex r1: 5 findings
- codex r1 F1 [blocker] a grant is keyed by spec path, so an overlapping evaluation or an outside client could receive it => fixed (spec D2 and plan step 1: the agent grant is bound to the evaluation; overlap tests in both orders)
- codex r1 F2 [blocker] the denied-project-ref test could pass without loading the project file => fixed (plan Tests: listed project entry as positive control, spy on resolve_cloud)
- codex r1 F3 guide understates the cost and leaves "limit ends" ambiguous => fixed (plan step 2)
- codex r1 F4 D4 has no direct failure test => fixed (plan Tests: gate error test)
- codex r1 F5 decisions called approved while intent and spec are draft => rejected: the approval commits for intent, spec and plan are made in that order once the review is clean; no code precedes them
- codex r2: 2 findings
- codex r2 F1 [blocker] a task created during the evaluation keeps a copy of the grant after it ends => fixed (spec D2 and plan step 1: the holder is emptied on exit and a live shared entry is required; child-task test)
- codex r2 F2 [blocker] no test drives the grant from the real lane to a client => fixed (plan Tests: hand-off test through run_evaluator and create_client)
- codex r3: 1 finding
- codex r3 F1 the child-task test should first assert the shared entry is still live => fixed (plan Tests)
- diff review codex r1: 2 findings
- diff review codex r1 F1 no test covered narrowing to the shared grant => fixed (tests/test_secrets_broker.py: overlapping evaluations with different grants each get only the intersection; fails with `& shared` removed)
- diff review codex r1 F2 the hand-off test bypassed the real client resolver and used one path for project and spec => fixed (tests/test_ci_native_lane.py: distinct paths, real resolver, only the session and SDK constructor faked; fails with the arguments swapped)
- diff review codex r2: 2 findings
- diff review codex r2 F1 the only listed-cloud test ran with the lane off => fixed (tests/test_secrets_broker.py: the grant is set and injected inside an evaluation with the lane on)
- diff review codex r2 F2 the hand-off test left the token variable set for later tests => fixed (tests/test_ci_native_lane.py: monkeypatch.setenv, so teardown restores it)
- diff review codex r3: 1 finding
- diff review codex r3 F1 the hand-off test failed falsely when the runner already exported `AGENT_OK` or `AGENT_NO` => fixed (tests/test_ci_native_lane.py: both names are deleted before the run)

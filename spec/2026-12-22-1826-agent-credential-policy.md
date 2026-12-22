---
status: approved
issue: 1826
intent: intent/2026-12-22-1826-agent-credential-policy.md
---

# Spec: the Jobs-lane credential policy covers the agent environment too

## Design

`inject_task_credentials` (`apps/backend/tfactory_secrets/broker.py:276-313`,
called only from `apps/backend/core/client.py:708-712`) is the only path that
puts broker-resolved values into an agent environment. The other two broker
consumers are the sandbox resolvers, already gated, and the operator CLI.

### D1. Same allowlist, same matching

`sandbox_credentials.py` gets one public reader,
`agent_allowed_refs(spec_dir) -> frozenset[str] | None`, over the mapping #1649
already keeps (`_JOBS_LANE_POLICY`, keyed by the absolute spec path, symlinks
not followed). `None` means unrestricted.

`inject_task_credentials` materialises a named credential (operator
`credentials:` or project `.tfactory.yml`) only when its `ref` is in the set,
and calls `resolve_cloud(provider)` only when `cloud:<provider>` is in the set.
A withheld credential is never resolved, so no secret file is written for it.
Its name is logged, its ref and value are not.

### D2. Lane on: only the evaluation's own grant

The #1649 mapping is keyed by spec path, and while evaluations of one spec
overlap, an entry set by one is visible to the others, including one that
found no policy. That is right for the sandbox resolvers (it can only
restrict), but for D2 it would hand an agent a grant its evaluation never
obtained. So the agent grant is also bound to the evaluation.
`jobs_lane_evaluation` gives each evaluation its own holder (a dict, spec key
to refs) in a `ContextVar`, `set_jobs_lane_policy` writes into it, and the
wrapper **empties** it when the evaluation ends. Emptying matters: a task
created during the evaluation copies the context, and the triager is scheduled
that way (`evaluator.py:2932`, `triager.py:2191`). Resetting the variable
would leave that copy granted; an emptied holder does not.

With `TFACTORY_CI_NATIVE_LANE=1`, `agent_allowed_refs(spec_dir)` returns the
grant in this context's holder for that spec, intersected with the shared
entry; if either is missing, the empty set. The sandbox resolvers do not
change.

So planner, generator and QA agents, and any client outside a granted
evaluation, get nothing: their "no entry" does not mean "no policy". The
planner and generator run before the lane has read the policy, possibly in
another process, with the default `coder` agent type, which includes Bash.

Cost, accepted: with the lane on and egress on, agents get broker credentials
only during an evaluation whose repository policy lists them, even for a
repository that has a policy. Repositories without a policy get none in the
agent environment.

### D3. Lane off

No entry is ever set with the flag off (`maybe_run_ci_native_lane` removes a
leftover and returns), so injection behaves as today.

### D4. Failure of the gate

The gate is read inside the existing `try` of `inject_task_credentials`. If it
raises, nothing is added to the environment and agent creation continues.

## Alternatives rejected

- **Consult the entry only** (no D2). Planner and generator agents would still
  receive credentials the policy denies.
- **Read the policy from GitHub at every client creation.** A synchronous
  network call and the GitHub token in `create_client`, plus a second copy of
  the lane's fail-closed reader. It can be added later if D2 proves too strict.
- **Inject nothing whenever the lane is on.** Simpler, but then the policy does
  not cover the path; it just removes it, even for listed refs.
- **Apply D2 only to GitHub specs** by reading `context/source.json`. That file
  is in the workspace, which candidate code can rewrite, so it must not loosen
  the gate.

## Risks

- An operator who switches the lane on and relies on agent-side broker
  credentials for a repository without a policy loses them. Documented in the
  guide; switching the lane off restores them. Nothing is deleted.
- While two evaluations of one spec overlap, the allowlists are intersected
  (#1649), so an agent may be denied a ref its own policy allows.
- A client created in a new thread that does not copy the context would get
  nothing. The evaluator creates its clients on its own task
  (`evaluator.py:187`, `_resolve_evaluator_client`).
- Not covered: the MCP server credentials that `create_client` takes from
  `core.mcp_credentials` (`apps/backend/core/client.py:985-1000`). That is a
  separate mechanism, not the broker injection this issue names.
- Not covered: values an agent already inherits from the backend process
  environment, and files the same OS user can read. This change limits what
  TFactory's broker adds, not what the host exposes.
- The repository identity gap recorded in #1649's spec (Risks) is unchanged.

## Verification

- O1: tests in `tests/test_secrets_broker.py`: a denied operator ref, a denied
  project ref and an unlisted cloud provider are absent; listed ones are
  present; `resolve_ref` is never called with the denied ref.
- O2: tests: flag `1` with no grant and with `spec_dir=None`; two overlapping
  evaluations in both orders, where only the one with its own grant gets
  anything; a client outside any evaluation while a grant exists; a child task
  after its evaluation ended.
- O1, hand-off: a test runs the real `run_evaluator` with the real lane against
  the fake GitHub and builds a Claude client inside it; the SDK environment
  holds the listed variable only.
- O3: the existing `inject_task_credentials` tests pass, with the flag unset.
- O4: review of the guide and CHANGELOG diff.
- D4: test: the gate raises with a configured fake credential; nothing is
  resolved or added.

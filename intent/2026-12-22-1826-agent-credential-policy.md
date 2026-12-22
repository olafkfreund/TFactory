---
status: approved
issue: 1826
author: olafkfreund
---

# Intent: the Jobs-lane credential policy covers the agent environment too

## Problem

PR #1824 (#1649) lets a repository's `.factory.yml` limit which broker
credentials the Jobs lane may resolve. The limit is applied only by the two
resolvers in `apps/backend/tools/runners/sandbox_credentials.py`. A third path,
`inject_task_credentials` (`apps/backend/tfactory_secrets/broker.py`), puts
broker credentials into the environment of the agents TFactory starts, and does
not consult the policy. With egress opted in, an agent can receive a credential
the policy denies to Jobs.

## Proposed outcome

- **O1.** While a verify runs under a repository policy, an agent gets only the
  broker credentials whose ref (or `cloud:<provider>`) the policy lists. A
  denied credential is not resolved at all.
- **O2.** With the CI-native lane switched on, an agent gets no broker
  credentials unless the evaluation it belongs to obtained a policy grant.
- **O3.** With the lane switched off, agent credential injection behaves as
  before.
- **O4.** The guide and the CHANGELOG describe the new behaviour and no longer
  say the agent environment is not limited.

## Affected users and systems

Operators who switch on both egress and `TFACTORY_CI_NATIVE_LANE`. Both are off
by default, and the lane is not merged yet.

## Constraints

- Fail closed. Delete and rewrite nothing.
- The decision stays in process memory, never in the workspace (#1649).
- Based on the branch of PR #1824; it reaches `dev` only after #1824 has.
- No change to secrets, tokens or access settings.

## Open questions

None. Whether the policy covers this path was decided under the owner's
pre-approval of 2026-12-22: it does, failing closed.

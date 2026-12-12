---
status: approved
issue: 1787
author: olafkfreund
---

# Intent: the agent prompt can carry the repository's org context pack

## Problem

A TFactory agent that starts in a customer repository sees, at most, that repository's `CLAUDE.md` (opt-in through `USE_CLAUDE_MD`, `apps/backend/core/client.py`). It does not see `CONTRIBUTING`, `CODEOWNERS`, `AGENTS.md`, the pull request and issue templates or the ADRs, so it plans and writes tests without the rules a human contributor would read first.

The hub ships a builder for exactly this (`factory_common.org_context.build_org_context`, Factory#3866, merged in Factory#4002): one bounded, redacted prompt section with a digest. TFactory's vendored `factory_common` (`apps/web-server/factory_common`) is pinned to a hub commit older than that module, nothing calls it, and the backend, where the prompt is built, holds no copy of the package.

## Proposed outcome

- **O1.** With the new flag unset, the agent's system prompt is byte-identical to today's, with `USE_CLAUDE_MD` on and off.
- **O2.** With `TFACTORY_ORG_CONTEXT=true` and a repository holding `CONTRIBUTING.md` and `CODEOWNERS`, the system prompt holds the pack's section with both files in it.
- **O3.** With the flag on, `CLAUDE.md` text appears in the system prompt exactly once (inside the pack), also when `USE_CLAUDE_MD=true`.
- **O4.** With the flag on and a repository holding none of the pack's files, the system prompt is the base instructions alone and client creation does not fail.
- **O5.** The vendored `apps/web-server/factory_common` holds `org_context.py`, byte-identical to the hub at a pin on hub `main`.
- **O6.** With the flag on in a process that cannot import the builder, the system prompt is the same as with the flag unset and client creation does not fail.

## Affected users and systems

- TFactory backend: `create_client` in `apps/backend/core/client.py` (every agent type that builds its prompt there).
- The vendored `apps/web-server/factory_common` and its drift gate (`.github/workflows/factory-common-drift.yml`).
- Operators who set agent environment variables. No user sees a change until the flag is set.

## Constraints

- Off by default. No deploy, chart or secret change is needed to merge.
- The pack informs the agent only. Approvals, CI choice and secret bindings stay enforced in code.
- The vendored module is a byte copy; TFactory does not edit it.
- One vendored copy, as today: no second copy under `apps/backend` and no change to the drift gate.
- A flag-on run never fails because the builder is unavailable.
- Same flag rule and `CLAUDE.md` rule as the AIFactory slice (AIFactory#2331), so the two portals behave alike.
- Not in this task: branch rules in the pack (`branch_rules`), a per-project settings toggle, AIFactory and PFactory adoption.

## Open questions

None. Factory#3866's plan left one choice to each adoption issue: whether the `CLAUDE.md` injection is switched off when the pack is on. This intent takes "yes" (O3), as AIFactory#2331 does, because the pack already holds `CLAUDE.md` and both on would inject it twice.

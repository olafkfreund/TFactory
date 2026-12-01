---
status: approved
issue: 1731
intent: intent/2026-12-01-1731-isolated-designer-auth.md
---

# Spec — Authenticate the isolated acceptance designer

## Design

Use `CLAUDE_CODE_OAUTH_TOKEN` as the only credential input for the opt-in acceptance designer. In `apps/backend/agents/acceptance_design.py`, require a nonblank token before SDK construction. Start the temporary home and working directory first, replace the subprocess environment with the explicit token and the allowlisted launch and TLS variables, and restore the caller's environment when the command exits. In the acceptance-design branch of `apps/backend/core/client.py`, pass that explicit token to the SDK. Do not consult TFactory profiles, normal CLI credential stores, or Anthropic proxy configuration on this branch. Keep the ordinary SDK authentication paths intact.

The existing three-field JSON request continues to work with the explicit credential. Accept a fourth optional field, `max_budget_usd`, for Factory's designer-only preflight. Accept only a finite JSON number greater than zero and at most 1. Reject booleans, strings, null, and out-of-range values before constructing the SDK client. Forward a valid supplied limit to `ClaudeAgentOptions.max_budget_usd` and leave the option unset on ordinary designer requests. Preserve the single turn and existing timeout, empty settings, no tools or MCP servers, disabled memory and persistence, and fixed diagnostic boundary.

Keep the existing bundle and runtime receipt shape. Return the served model and measured cost when the SDK provides them. A missing credential or SDK authentication rejection produces a fixed sanitized error. Exclude the credential, environment values, and raw provider diagnostics from the response and logs. The expected consumer is [Factory PR #3975](https://github.com/olafkfreund/Factory/pull/3975).

## Alternatives rejected

- Reuse the ordinary SDK credential resolver. Its profile and credential fallback can select an account that the pilot operator did not authorize.
- Copy the normal Claude home into the temporary directory. It would bring user context into independent test design.
- Infer SDK authentication from the signed-in CLI. That check passed before both independent arms failed.

## Risks

The explicit credential may be rejected or expire. Local tests can establish isolation and protocol compatibility, and a separately authorized designer-only smoke is required to establish provider acceptance. The SDK's budget option cannot guarantee zero provider-side overrun, so Factory retains its independent accounting and dispatch gate.

## Verification

Exercise the acceptance designer through its subprocess protocol with a fake SDK and a synthetic token. Assert temporary HOME and cwd are already active at client construction. Test blank or absent credentials, ignored proxy and profile settings, valid and invalid budget inputs, a legacy request, rejected provider authentication, and no secret or raw diagnostic output. Rerun the ordinary client and session isolation tests. Publish the compatible source to `dev` only after owner authorization. The metered smoke is a separate decision.

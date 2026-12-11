---
status: approved
issue: 1736
intent: intent/2026-12-02-1736-designer-console-api-key.md
---

# Spec — Authenticate the isolated metered designer with a Console API key

## Design

For the isolated `agents.acceptance_design` entry point, require one nonblank runtime `ANTHROPIC_API_KEY`. Reject a nonblank `CLAUDE_CODE_OAUTH_TOKEN`, whether supplied alone or alongside the key. Validate the explicit positive finite SDK spend limit before creating the client. The maximum stays $1, including on a metered journey when Factory supplies a smaller remaining allocation.

The isolated branch in `core.client.create_client` passes the Console key and the accepted budget to the SDK inside the existing temporary home and cwd. Retain the current empty tools, settings and MCP, single-turn execution, no persistence, and bounded diagnostics. The allowlist excludes other API keys, proxy settings and profile credentials. The ordinary TFactory SDK auth selection is unaffected.

Keep the existing bundle, usage and error contract. Anonymous failures stay generic and usage without a measured charge stays unknown. The published revision is handed back to Factory #3978, which owns selection of the metered route and accounting. Older OAuth-only checkouts are incompatible with this route.

## Alternatives rejected

- Forward both credentials with precedence rules. This makes it hard to prove which account the smoke used.
- Change default SDK authentication for all agents. Only the isolated metered designer needs this credential contract.
- Use an uncapped client for journey designs. Every call through this route must retain its validated SDK guard.

## Risks

A valid-looking key can fail entitlement or billing checks at the provider. Offline tests can prove the correct SDK inputs and error handling. Runtime verification needs a separately authorized Factory smoke. The SDK cap remains a guard and a charge overrun must remain visible for reconciliation.

## Verification

Use fake credentials, fake provider events and the existing focused designer tests to verify exact environment isolation, required budget and key, OAuth-only and mixed refusal, and unchanged bundle and error handling. Run the ordinary auth regression and lint/type checks from the existing TFactory workflow. After green CI and authorized publication to `dev`, give Factory an exact fetchable compatible revision. No live request is part of this issue's local verification.

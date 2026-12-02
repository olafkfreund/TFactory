---
status: approved
issue: 1736
author: olafkfreund
---

# Intent — Use a Claude Console key for the metered acceptance designer

## Problem

The isolated TFactory acceptance designer currently accepts a forwarded Claude OAuth token. The Factory pilot needs to verify a deliberately metered Console API-key route independently of its subscription routes. The existing isolated adapter cannot select that credential.

## Proposed outcome

The isolated acceptance-design SDK path accepts an explicit runtime Claude Console key and keeps its existing call and spend bounds. Missing or mixed credentials fail before a provider call. A compatible, tested revision can be pinned by Factory #3978.

## Affected users and systems

The owner-operated Factory pilot and TFactory's isolated acceptance-design launcher.

## Constraints

Preserve the temporary runtime, no-tools boundary, budget limit, validated receipts and sanitized diagnostics. Retire forwarded OAuth on this isolated path and preserve ordinary TFactory credential behavior. No secrets in commands, logs, or artifacts. No live request, deployment, or subscription credential change is part of the initial verification.

## Open questions

None for this intent. The spec will define the Factory-to-TFactory credential contract and compatibility check.

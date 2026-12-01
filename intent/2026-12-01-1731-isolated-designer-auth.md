---
status: approved
issue: 1731
author: olafkfreund
---

# Intent — Authenticate the isolated acceptance designer

## Problem

Both independent arms of the December 1 pilot failed during the isolated SDK login. The signed-in CLI and service preflight passed, but the SDK could not authenticate in its own credential environment. Both arms stopped before candidate dispatch. [Factory campaign evidence](https://github.com/olafkfreund/Factory/issues/3882#issuecomment-7306466801)

## Proposed outcome

The opt-in designer supports an explicitly selected Claude OAuth credential inside its isolated runtime. The Factory harness can exercise that same path with a bounded synthetic fixture and receive a validated test bundle and sanitized runtime receipt. Missing or rejected credentials produce a fixed diagnostic before candidate dispatch.

## Affected users and systems

TFactory's acceptance designer and the Factory acceptance pilot operator.

## Constraints

Keep the empty settings, temporary home and working directory, disabled tools and MCP, memory and persistence restrictions, and diagnostic redaction. Preserve ordinary TFactory authentication. Do not put provider credentials into artifacts or diagnostics. Any metered provider call and TFactory branch push require separate authorization.

## Open questions

The provider must still accept the explicitly supplied campaign credential in the isolated process. An authorized smoke will establish that after offline verification.

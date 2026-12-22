---
status: approved
issue: 1660
author: olafkfreund
---

# Intent: onboarding wizard copy says what TFactory is for

## Problem

TFactory is the test and verification portal, but its onboarding wizard still uses
AIFactory's copy. It tells a new user that TFactory will "generate code and
build features", "handle the implementation", and "build amazing software".
The welcome subtitle was fixed earlier; these onboarding strings were left
out of that change. This is Factory#3873 X-4.

## Proposed outcome

- **O1.** In every shipped locale (en, fr, pt-BR), the onboarding wizard's
  first feature card and the spec-driven card describe TFactory's test and verification job,
  and the completion subtitle no longer promises to build software.
- **O2.** Nothing else changes: every other onboarding string, the keys,
  and the frontend tests, lint and typecheck results stay as they are.

## Affected users and systems

New TFactory users who see the onboarding wizard. Files:
`apps/frontend-web/src/shared/i18n/locales/{en,fr,pt-BR}/onboarding.json` only.

## Constraints

- Only string values change; the keys stay, so no component changes.
- Every locale changes together.
- No claim of a feature TFactory does not have.

## Open questions

None. The owner pre-approved the #3873 sweep (2026-12-09).


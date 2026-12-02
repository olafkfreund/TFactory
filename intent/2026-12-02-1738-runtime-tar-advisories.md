---
status: approved
issue: 1738
author: olafkfreund
---

# Intent — Clear the TFactory runtime npm tar advisories

## Problem

TFactory's required runtime image scan found 17 fixable high or critical vulnerabilities on Console-key auth PR #1737, which did not change the Docker build inputs. The first five reported advisories identify npm `tar` and list 8.0.0 as the first fixed version. The pinned Node image supplies npm 11.19.1 with `tar` 7.5.22, and the Dockerfile copies that npm tree into the runtime image. [Failing scan](https://github.com/olafkfreund/TFactory/actions/runs/46887298871/job/143481711330)

## Proposed outcome

A tested runtime image clears the normal vulnerability scan while retaining its CLI and build capabilities. After the fix lands on `dev`, TFactory #1737 can be refreshed and rechecked.

## Affected users and systems

TFactory's runtime image, P0 acceptance CI, and the Factory acceptance-designer follow-up dependent on #1737.

## Constraints

Maintain digest pinning, ordinary CI and security scanning. Preserve compatible Node and npm behavior and the existing CLI verification. Keep the image fix out of the auth PR. No deployment, live cluster action or metered smoke is part of this task.

## Open questions

- Which installed package paths account for all 17 findings?
- What is the smallest compatible fix for the affected runtime copies, given that the current npm release still declares a 7.x tar dependency?

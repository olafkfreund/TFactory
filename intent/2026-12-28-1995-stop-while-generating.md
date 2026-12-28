---
status: approved
issue: 1995
author: olafkfreund
---

# Intent: Stop also ends a run that is writing its tests

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Problem

An ingested run can be stopped while its planner runs. While it writes tests (`generating`),
`POST /api/tasks/{id}/stop` answers 404 "Task is not running" and the run goes on spending money (#1995).

## Proposed outcome

- **O1.** Stop ends a run in `generating`; no further paid session, replan or verify follows.
- **O2.** A generator that is slow to end gets 202, stays stopped, and rerun waits until it has ended.
- **O3.** A stopped run can be run again or replaced by a new ingest.

## Affected users and systems

Everyone who stops an ingested run.

## Constraints

A stop while the verify Job is being created stays refused. The evaluator and triager stages stay as they are.

## Open questions

None.

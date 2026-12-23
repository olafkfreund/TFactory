---
status: approved
issue: 1844
author: olafkfreund
---

# Intent: a bare task id must not reach another project's task

## Problem

A task id without a project (`spec1`) is matched to a project by looking at
which project folders exist. While project A's task is being replaced, or
after that replacement was killed, A's folder is absent. If project B has a
task with the same name, the bare id then means B's task.

Reproduced on a temporary workspace, with a real re-ingest of A killed after
the old folder was moved aside:

- bare delete removed B's task folder;
- bare dismiss marked B's run dismissed;
- the lookups behind stop (HTTP), rerun (local MCP) and status all returned B.

A killed replacement stays that way until someone ingests or deletes A again,
so this is not only a short window.

Bare ids are in use today:

- CFactory: test-task reads, and Remove, recover and stop actions.
- AIFactory: reads of a test task and its verdicts.
- TFactory: the browser tool that dismisses a run, status reads of ingested
  tasks, the MCP tools.

## Proposed outcome

- **O1.** While A's task is being replaced, or after that was killed, a bare id
  never deletes, dismisses, stops, reruns, recovers, merges or otherwise
  changes B's task. The caller is told to name the project.
- **O2.** In the same state, a bare id never returns B's status, report, logs
  or files as if they were A's.
- **O3.** An id that names the project keeps working as today for both A and B.
- **O4.** A bare id that only one project holds keeps working as today.
- **O5.** O1 and O2 hold for every place that accepts a bare id, in the web
  server and in the MCP tools.

## Affected users and systems

TFactory web server and MCP tools. Callers: the TFactory portal, CFactory,
AIFactory. Anyone who has two projects with a task of the same name.

## Constraints

- Must not refuse bare ids in general: the callers above send them.
- Must not change how #1843 guards writes to a task folder.
- No data migration.
- A caller must not learn about projects they cannot see.

## Open questions

The owner accepted every recommendation below on 2026-12-23.

1. Should bare ids be refused completely for actions that change a task?
   Recommendation: no. It would break CFactory's Remove, recover and stop.
   Refuse only while the id could mean a project whose folder is absent.
2. A was deleted on purpose, then a repeated bare delete arrives and finds only
   B. Is this in scope? Recommendation: no. A no longer exists, so this is a
   different problem (callers should send the project). File a follow-up for
   CFactory and AIFactory to send it.
3. Cluster-mode MCP reads pick a project from the server's task list, which
   cannot show an absent folder. In scope? Recommendation: yes, fix it on the
   server side so the list or the lookup still counts A.

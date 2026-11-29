---
status: approved
issue: 1722
intent: intent/2026-11-29-1722-project-job-identity.md
---

# Spec: isolate verify Jobs across projects

## Design

At the detached verify dispatch in `apps/backend/agents/gen_functional.py`, preserve explicit
`JOB_ID` supplied by AgentService. For the direct-ingest path, derive the ID from the resolved
registered project and the spec slug in the verified
`workspaces/<project_id>/specs/<spec_id>` workspace. This is the canonical path
`apps/web-server/server/routes/specs.py` creates after resolving and validating both identifiers.
Use filesystem ownership and workspace structure as the authority. Keep the current behavior
for unregistered CLI layouts outside that direct-ingest workspace.

Encode the two identity fields unambiguously and use a namespaced, fixed-length digest so the
whole tuple fits the 255-character durable key without truncation. Pass the resulting Job ID
through the existing dispatch interface. Kubernetes names, workspace references, durable rows and
completion IDs already derive from that value. Retries reuse the original IDs in stored worker
references and outbox envelopes.

Before restoring a packed result, validate that the durable row belongs to the spec worker
reference. Use the stored spec location and workspace URI to catch a historical bare-ID row
owned by another project. A mismatch must leave that spec pending with an auditable diagnostic.
Accept old matching records under their existing IDs. No migration or regeneration of
already queued receipts is required.

## Alternatives rejected

- Hash more of the spec slug in the Kubernetes Job name. The slug is identical across both
  projects, and the same bare ID still keys the database and outbox.
- Scope only the completion event UUID. The Kubernetes and durable-state collisions would
  remain.
- Introduce per-attempt sequencing here. The broader attempt lifecycle and ordering are
  tracked in [#1718](https://github.com/olafkfreund/TFactory/issues/1718).

## Risks

A release can overlap existing packed Jobs. Their worker references and event IDs must still
work, and a historically collided row must never drive another project's restore. Aliases for
one registered project must yield the same identity after resolution. Explicit AgentService IDs
must preserve current state lookups.

## Verification

- Dispatch the same slug under two registered projects. Assert distinct IDs, Kubernetes
  names, durable records, workspace references and completion event IDs. Leave both receipts
  pending at once and verify both survive, with stable replay and distinct correlation keys.
- Cover the explicit AgentService ID, the legacy CLI layout, canonical project aliases,
  delimiter and long identifiers, and overlapping old worker references. A matching legacy
  record still restores and a foreign row cannot restore or publish.
- Run the focused dispatch, workspace and outbox tests. After release, verify the regular
  Factory P1 journey can reconcile both TFactory receipts on one CFactory item.

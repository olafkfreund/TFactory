---
status: approved
issue: 1915
author: Olaf Krasicki-Freund
---

# Intent: a chart install can keep the app data folder

## Problem

`charts/tfactory` mounts an `emptyDir` at `/home/nonroot/.tfactory` and offers
nothing else. An upgrade, rollout or eviction deletes the folder.

Lost:

- `projects.json`, the project registry (`PROJECTS_BACKEND=json` is the default);
- `workspaces/<project>/specs/`, the specs, verdicts and reports of verification
  runs (`TFACTORY_WORKSPACE_ROOT` is unset, so it is `~/.tfactory`), and
  `outbox/`, completion events not yet delivered;
- cloned repositories, when `workspaces.enabled=false`;
- `settings.json`, `api-profiles.json`, `claude-profiles.json`, the CLI and MCP
  credential files, `memories/`, `logs/` and the other portal data;
- `.jwt_secret` and `.token`: sessions are logged out and the API token changes.

Kept: the database (`DATABASE_URL` from a Secret; the SQLite file is not used),
the KMS key and other chart-referenced Secrets, and, when
`workspaces.enabled=true`, the cloned repositories on that volume. That volume
does not hold the run data above.

## Proposed outcome

- **O1.** An operator can keep the folder on a volume, the chart's own claim or
  an existing one.
- **O2.** An upgrade that does not ask for it renders the same manifests,
  also with `--reuse-values`.
- **O3.** A setting that would leave pods unable to attach the volume fails at
  render time.
- **O4.** The chart README says what is lost, how to turn the volume on without
  losing the current contents, and when the claim is deleted.

## Affected users and systems

People who install with `charts/tfactory`. factory-gitops uses its own
manifests and volume and is not affected.

## Constraints

Off by default. No new dependency or service. Keep the read-only root
filesystem and the `nonroot` user. No cluster is contacted.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23: see the
spec.

## Sister charts (read only, origin/dev, 2026-12-25)

- AIFactory (`d0d1580c`) has the same fault:
  `charts/aifactory/templates/deployment.yaml:856-857` is an `emptyDir` at
  `/home/nonroot/.aifactory`. Not changed here.
- PFactory (`35c3b43e`) already has `persistence.data`, off by default. It only
  comments on the ReadWriteOnce limit. Not changed here.

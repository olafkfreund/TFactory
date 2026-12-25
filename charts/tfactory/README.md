# AIFactory Helm chart

Production Helm chart for self-hosted enterprise deployments of
AIFactory (Epic #26). PSS-restricted by default; NetworkPolicy-
enforced egress; integrates with the four major external-secret
backends (Vault, AWS Secrets Manager, Azure Key Vault, GCP Secrets
Manager).

## Quick start (POC mode — bundled Postgres)

```bash
helm dep update
helm install aifactory ./charts/aifactory \
  --set postgres.bundled=true \
  --set image.repository=ghcr.io/olafkfreund/aifactory \
  --set image.tag=1.0.0
```

## Production install (external Postgres + ExternalSecrets + OIDC)

See [guides/deployment/helm-install.md](../../guides/deployment/helm-install.md)
for the full operator runbook — per-cloud setup, secret seeding,
migration job mode, customCABundle for TLS-intercepting proxies.

## Values surface

`values.yaml` is the primary config surface. Schema-validated via
`values.schema.json` (so `helm lint --strict` catches typos).

| Section | Purpose |
| --- | --- |
| `image` | Container image reference (override repo for mirror registries). |
| `replicaCount` | Pinned to 1 for v1.0 (WebSocket fan-out limitation). |
| `resources` | CPU/memory requests + limits. |
| `podSecurityContext` / `containerSecurityContext` | PSS-restricted defaults. |
| `service` / `ingress` | Network exposure. |
| `serviceAccount` / `rbac` | Pod identity. |
| `networkPolicy` | Default-deny + 443 egress allowlist. |
| `migrations` | With `autoApply=false`, a pre-install/pre-upgrade hook Job runs `alembic upgrade head` before pods roll (no init container). The database Secret must exist before the first install: ExternalSecret- and bundled-managed Secrets are unavailable at pre-install, so pre-create it or install once with `autoApply=true`. |
| `persistence.data` | Optional PVC for the app data directory (off; see below). |
| `postgres` | External (default) or bundled CNPG sub-chart. |
| `externalSecrets` | One of: vault / aws-sm / azure-kv / gcp-sm. |
| `oidc` | OIDC SSO settings (Epic #26 P3). |
| `kms` | At-rest encryption backend (Epic #26 P2 — see below). |
| `global.customCABundle` | TLS-intercepting proxy support. |
| `extraEnv` | Extra env entries for the portal pod and the regression CronJob (see below). |

## Object store (`extraEnv`)

Nix test lanes pack the workspace into an S3-compatible object store, and the
chart does not deploy or configure one. Without it those lanes do not run: a
verify reports `not_run`, and a regression run stops with an error and saves
nothing. Set the variables with `extraEnv`:

| Variable | Value |
| --- | --- |
| `S3_ENDPOINT` | Store URL, reachable from the portal pod and the lane Job pods. |
| `S3_BUCKET` | An existing bucket (default `factory-artifacts`). |
| `S3_ACCESS_KEY` / `S3_SECRET_KEY` | Credentials; take them from a Secret. |
| `S3_REGION` | Optional (default `us-east-1`). |

```yaml
extraEnv:
  - name: S3_ENDPOINT
    value: http://minio.minio.svc.cluster.local:9000
  - name: S3_BUCKET
    value: factory-artifacts
  - name: S3_ACCESS_KEY
    valueFrom:
      secretKeyRef:
        name: tfactory-object-store
        key: s3-access-key
  - name: S3_SECRET_KEY
    valueFrom:
      secretKeyRef:
        name: tfactory-object-store
        key: s3-secret-key
```

With `TFACTORY_VERIFY_EXEC=kubejob`, also set
`TFACTORY_VERIFY_PROVIDER_SECRET_NAME` to a Secret that holds `s3-access-key`
and `s3-secret-key`. Otherwise the keys are copied as plain values into the
verify Job spec. That setting reads every other provider secret from the same
Secret too, as optional keys, so a key missing from it does not reach the Job.
`S3_REGION` is not passed on to kubejob verify Jobs; they use `us-east-1`.

The default NetworkPolicy only allows egress to public addresses on 443, so the
example address above is blocked. A store in another namespace needs the same
rule for the portal and CronJob and for the lane Job pods:

```yaml
networkPolicy:
  egress:
    extraRules: &store
      - to:
          - namespaceSelector:
              matchLabels:
                kubernetes.io/metadata.name: minio
        ports:
          - protocol: TCP
            port: 9000
  jobPods:
    extraEgressRules: *store
```

Do not repeat a name the chart already sets.

## At-rest encryption (`kms`)

**User story.** As an operator moving off the local Fernet key, I want
`kms.backend=aws_kms` to either work or tell me what is missing — never to give
me a running pod whose every credential write fails hours later
(AIFactory#1290).

`kms.backend` is one of five values. Each needs something before the pod can
encrypt; selecting one without it fails `helm template` with the name of the
value you left out.

| `kms.backend` | You must also set | Where it lands |
| --- | --- | --- |
| `fernet` (default) | `kms.fernetKeyRef` (name/key of a Secret) | Secret ref |
| `aws_kms` | `kms.awsKmsKeyId` (ARN, id, or alias) | ConfigMap |
| `vault_transit` | `kms.vaultAddr` + `kms.vaultTokenRef.name` (Secret holding a token with transit encrypt/decrypt caps); `kms.vaultTransitKey` defaults to `tfactory-root` | URL in ConfigMap, token via Secret ref |
| `azure_kv` | `kms.azureKeyvaultUrl` + `kms.azureKeyvaultKey` (credentials come from the pod's managed identity via `DefaultAzureCredential`) | ConfigMap |
| `gcp_kms` | `kms.gcpKmsKeyName` (`projects/…/cryptoKeys/…`); credentials come from Workload Identity | ConfigMap |

Key **identifiers** are not secrets and ride the ConfigMap. The only two real
credentials — the Fernet key and the Vault token — come from Secret refs. Never
put either in a values file: it ends up in `helm get values` and in whatever git
repo holds the release.

**Unset behaviour.** Leave `kms` alone and you get `fernet` with the
`tfactory-kms` Secret, which is what the default install provisions.

**If the key does not actually arrive** (empty Secret, a values file setting it
to `""`, an unreachable KMS) the chart cannot see it — so the app refuses to
start when a *non-default* backend was selected and cannot be constructed. The
unconfigured default is unaffected and boots as before.

## App data persistence (`persistence.data`)

The portal writes to `/home/nonroot/.tfactory`. By default that is an
`emptyDir`, so an upgrade, a rollout or an eviction deletes it:

- `projects.json`, the project registry (unless `APP_PROJECTS_BACKEND=db`);
- `workspaces/`, the specs, verdicts and reports of verification runs, and
  `outbox/`, completion events not yet delivered;
- `settings.json`, `api-profiles.json`, `claude-profiles.json` and the other
  saved CLI and MCP credentials;
- `.jwt_secret` and `.token`: every session is logged out and the API token
  changes.

The database (`DATABASE_URL`), Secrets the chart references and the
`workspaces.enabled` volume (cloned repositories) are kept either way. That
volume does **not** hold the files above. With `workspaces.enabled=false`,
cloned repositories are in this folder too: size the claim for them.

To keep the folder on a PVC (`<release fullname>-data`), add this to your
values file. Put it in the file, not in `--set`: a later `helm upgrade -f
<your values>` that does not carry it turns persistence off and **deletes the
claim and its data**.

```yaml
persistence:
  data:
    enabled: true
    # size: 10Gi, storageClass: "", or existingClaim: <your claim>
```

Enabling it replaces the pod, so copy the current contents out first and back
in afterwards. Let runs finish first, and do not use the portal or start runs
from the copy until the final restart: changes made then are lost. The new pod
starts on the empty volume, so until then the portal shows no projects and has a
new token and JWT secret; the copy back overwrites them. The archive
holds secrets: keep it private and delete it when done. Add `-n <namespace>` to
the commands if the release is not in your current namespace.

```bash
umask 077
kubectl exec deploy/<name> -- sh -c 'cd /home/nonroot/.tfactory && find . -mindepth 1 -maxdepth 1 -exec tar -cf - {} +' > tfactory-data.tar
tar -tf tfactory-data.tar > /dev/null
```

Stop if either command printed an error: the upgrade destroys the only other
copy. Only when both succeeded:

```bash
helm upgrade <release> charts/tfactory -f <your values> &&
  kubectl rollout status deploy/<name> &&
  kubectl exec -i deploy/<name> -- sh -c 'umask 0 && tar -C /home/nonroot/.tfactory -xf -' < tfactory-data.tar &&
  kubectl rollout restart deploy/<name>
```

If the copy back reports an error, keep `tfactory-data.tar`: it is the only
copy. For `Permission denied` under a read-only folder, run
`kubectl exec deploy/<name> -- chmod u+w /home/nonroot/.tfactory/<folder>`,
then the last block's copy back and restart again.

- The claim the chart creates is deleted by `helm uninstall`, by disabling
  persistence (including an upgrade that omits the value) and by rolling back to
  a release without it. Back it up first.
- More than one replica (or autoscaling) needs `accessMode: ReadWriteMany`. That
  only lets the volume attach: several replicas writing one data folder is not
  supported or tested.
- `podSecurityContext.fsGroup` (65532) makes the volume writable for the pod;
  the root filesystem stays read-only. Some storage ignores `fsGroup` (NFS, for
  example): there the claim root must already be writable by uid or gid 65532.
  With persistence on the chart also sets
  `fsGroupChangePolicy: OnRootMismatch` (unless you set one), so a restart does
  not make saved `0600` files group-readable; the app then refuses
  `mcp-credentials.json`. Where `fsGroup` applies, an `existingClaim` whose root
  is not yet group 65532 and group-writable is changed recursively once on first
  mount: afterwards run `chmod 600` on `mcp-credentials.json`,
  `credentials.json`, `.jwt_secret` and `.token`.
- The regression CronJob keeps its own `emptyDir` for the app data folder. Its
  runs and baseline are written to the workspaces volume, under
  `<mountPath>/<project>/regression/`, and are kept.
- Unless `workspaces.accessMode` is `ReadWriteMany`, the CronJob pod is required
  to run on the portal pod's node, because that is where the volume is attached.
  It stays `Pending` while no portal pod is scheduled or that node has no room
  for `regressionSchedule.resources`, and no later run starts until that Job
  ends. `ReadWriteOncePod` cannot be shared, so the render fails.
- Kubernetes ends a regression Job after
  `regressionSchedule.activeDeadlineSeconds` (default 82800, 23 hours), time
  spent `Pending` included, and the next scheduled run can then start. All
  listed projects share the limit. The Job is then marked failed with reason
  `DeadlineExceeded` and its pod, with the log, is removed. The project whose
  run was cut off records no result and requests no revert; projects already
  finished keep theirs, and projects listed after it do not run. That repeats on
  every run that hits the limit, so raise the value then (`null`: no limit). The lane Jobs it
  started end on their own timeout. A cut-off run can leave a `_nixrun-*` folder
  (a copy of the checkout) at the root of the workspaces volume, and the lane's
  workspace archives (keys under `tfactory/_/tfsbx-`) in the object store; delete
  them while no run or verify is going.
- Taints on that node must be covered by the `tolerations` value: tolerations a
  RuntimeClass adds to the portal pod do not reach the CronJob pod.
- A portal upgrade during a run may wait for the volume until the run ends.
  Delete the regression Job to release it.
- After upgrading from a chart without this node rule, look in `kubectl get jobs`
  for an unfinished `<fullname>-regression-*` Job (for release `tfactory`,
  `tfactory-regression-*`) whose pod cannot attach the volume, and delete it: it
  keeps its Job active, and no new run starts.
- A Job created before the upgrade to a chart with the time limit has none:
  delete any unfinished `<fullname>-regression-*` Job once.

## Requirements

- Kubernetes 1.27+
- Helm 3.16+
- (optional) `cloudnative-pg` chart repo (when `postgres.bundled=true`)
- (optional) External Secrets Operator installed cluster-wide
  (when `externalSecrets.enabled=true`)

## License

Dual-licensed: MIT OR GPL-3.0 — see [LICENSE](../../LICENSE).

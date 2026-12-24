# Credential Broker — authenticate agents to cloud environments

> TFactory's agents can authenticate to **Google Cloud, AWS, Azure, Kubernetes**
> and generic APIs using credentials pulled from a **vault** (Azure Key Vault,
> AWS Secrets Manager, GCP Secret Manager, HashiCorp Vault) or **local encrypted
> files** (sops / age / agenix) — never baked into the repo. Resolution is
> off by default and gated by an explicit per-project **egress opt-in** with an
> honest egress manifest.
>
> Epic [#62](https://github.com/olafkfreund/TFactory/issues/62). Design:
> `docs/plans/2026-05-30-credential-broker-design.md`.

## TL;DR

```bash
# 1. Reference secrets by a backend-prefixed ref (no values in the repo)
#      env:NAME · sops:file#key · agenix:x.age · vault:path#field
#      azurekv://vault/name · aws-sm://name#field · gcp-sm://proj/secret[/ver]

# 2. Opt into egress in .tfactory.yml (default: OFF -> no cloud creds resolved)
cat >> .tfactory.yml <<'YAML'
egress:
  enabled: true
  destinations:
    - { name: staging-api, host: api.staging.example.com }
credentials:
  gcp:         { ref: "gcp-sm://my-proj/tfactory-sa", as: GOOGLE_APPLICATION_CREDENTIALS, kind: file }
  staging_api: { ref: "vault:secret/data/staging#token", as: STAGING_API_TOKEN }
YAML

# 3. See exactly what would leave your network (secret-free)
python -m tfactory_secrets.cli audit .

# 4. Run the pipeline as usual — the agent inherits the resolved env + cred files.
```

## Secret reference syntax

| Backend | Ref form | Resolves via |
|---|---|---|
| Environment | `env:NAME` | the named env var |
| Local file (plain) | `file:/path[#field]` | read file (optionally a `key: value` field) |
| sops | `sops:file.enc.yaml#key` | `sops -d` |
| age / agenix | `age:f.age` · `agenix:x.age` | `age`/`rage -d -i <identity>` |
| HashiCorp Vault | `vault:secret/data/app#field` | `hvac` (KV-v1/v2), `VAULT_ADDR`/`VAULT_TOKEN` |
| Azure Key Vault | `azurekv://vault-name/secret` | `azure-identity` + `azure-keyvault-secrets` |
| AWS Secrets Manager | `aws-sm://name#json-field` | `boto3`, region from `AWS_REGION` |
| GCP Secret Manager | `gcp-sm://project/secret[/version]` | `google-cloud-secret-manager` (ADC) |

Routing is driven entirely by the ref scheme (`tfactory_secrets.refs.infer_backend_from_ref`).
Cloud SDKs are imported **lazily** — an absent package makes only that backend
unavailable, never breaks TFactory.

## Auth & age identity

Cloud backends reuse each SDK's standard credential chain (the same ambient
sources `core/mcp_credentials.py` probes): Vault token/AppRole, Azure
`DefaultAzureCredential` (SP / Managed Identity / CLI), the boto3 chain (env /
`~/.aws` / profile / IRSA), and GCP ADC. For `age`/`agenix`, the identity is
found from `TFACTORY_AGE_IDENTITY` / `SOPS_AGE_KEY_FILE` / `AGE_IDENTITY_FILE`
or `~/.config/sops/age/keys.txt`.

## Configuration surfaces

- **Per-project** `.tfactory.yml` — `egress:` (opt-in + declared destinations)
  and `credentials:` (named refs → env var, `kind: env|file`). `kind: file`
  writes the value to a **0600** file in a per-task scratch dir and sets the env
  var to that path (kubeconfig, GCP ADC json).
- **Operator** `~/.tfactory/credentials.json` (chmod 600) — host-wide config
  read by the broker, with two blocks (a looser file mode still loads, with a
  warning). Values are always *references*, never secrets:
  ```json
  {
    "cloud": {
      "gcp": { "ref": "gcp-sm://proj/sa", "as": "GOOGLE_APPLICATION_CREDENTIALS", "kind": "file" }
    },
    "credentials": {
      "staging-db": { "ref": "vault:secret/data/staging/db#url", "as": "DATABASE_URL" }
    }
  }
  ```
  - `cloud` — provider → backend ref; the broker's cloud-provider fetch head.
  - `credentials` — named sets → backend ref, the host-wide analogue of the
    per-project `.tfactory.yml` `credentials:` block. On a name collision the
    per-project entry wins. Schema/loader: `tfactory_secrets/operator_config.py`.

## Egress posture (honest by default)

- **Default: OFF.** With no `egress.enabled`, the broker resolves **no** cloud
  credentials. Local backends (`env`, `localfile`) never egress.
- **`python -m tfactory_secrets.cli audit`** prints a secret-free manifest:
  every credential, its backend, its egress class + badge (🔒 local / 🏠
  self-hosted / ☁️ managed cloud), and the declared destinations.
- Resolved secret **values are never written to disk unencrypted** (file creds
  are 0600 in a per-task scratch dir, wiped on task end) and are **redacted from
  logs** (`tfactory_secrets.redaction`).

## Tooling

```bash
python -m tfactory_secrets.cli audit [project_dir] [--json]  # egress manifest
python -m tfactory_secrets.cli doctor                        # backend availability
python -m tfactory_secrets.cli resolve <ref> [--allow-egress] # redacted resolve
```

## Programmatic API

```python
from tfactory_secrets.broker import CredentialBroker

with CredentialBroker(project_dir, spec_dir, egress_allowed=True) as broker:
    token = broker.resolve_ref("vault:secret/data/app#token").value
    status = broker.resolve_cloud("gcp")   # CredentialStatus(available, source, env_vars)
    broker.apply_to_env(os.environ)        # merge resolved env for a subprocess
# cred files wiped on exit
```

## Sandbox credential injection (#73)

Network-enabled lanes (api / integration) can authenticate to the SUT/cloud
**inside** the Docker sandbox. Strictly gated:

- The **unit** lane runs `--network=none` and receives **no** credentials.
- A network-enabled lane gets broker-resolved creds **only when egress is
  opted in** — cloud tokens as env vars, and a kubeconfig (when materialised)
  bind-mounted **read-only** at `/root/.kube/config`.
- Materialised secret files are **wiped after the run**.

Seam: `tools/runners/sandbox_credentials.resolve_sandbox_credentials(project_dir,
spec_dir, network)` → `DockerRunner.run(..., secret_files=…)`; wired into the
Evaluator's pytest runner for the api lane.

## CI-native verify lane (#1649)

For repositories that already hold their test secrets in CI, TFactory can
dispatch a trusted workflow on GitHub and read the result, instead of
injecting credentials into its own sandbox. TFactory never reads or copies CI
secrets. GitLab is not supported yet.

Two opt-ins, both required:

- the backend runs with `TFACTORY_CI_NATIVE_LANE=1` (optional
  `TFACTORY_CI_NATIVE_TIMEOUT_S` sets the poll deadline);
- the repository's default branch has a `.factory.yml` that lists the `ci`
  lane.

```yaml
# .factory.yml on the default branch
verify:
  lanes: [ci, jobs]
  ci:
    workflow: factory-verify.yml
    required_jobs: [test]
    junit_artifact: junit
  jobs:
    secrets: [env:A, cloud:aws]
```

The result is one of four statuses: `passed`, `failed`, `blocked` (not
dispatched or not trusted, for example a refused dispatch or a run waiting
for approval) and `timeout`. The evidence is `ci_run` in
`findings/ci_lane.json`, the job-state row and a `## CI-native lane` section
at the top of the triage report. That section also says what the policy left
the Jobs lane: `limited to the policy's secret refs`, or `withheld` with the
reason (for example `no token`, or `jobs lane not allowed by policy`, which also
covers a `jobs` lane that names no secrets). It prints no ref and no value, and
it is left out when the process writing the report did not run the lane. `limited` is an upper bound: the egress opt-in and an
overlapping verify of the same spec can still withhold a credential.

To switch the lane off, unset `TFACTORY_CI_NATIVE_LANE`. From then on the
triage report leaves the section out, even for a spec that still has
`findings/ci_lane.json`, so a report regenerated after switching off no longer
shows the real CI result of an earlier run.

Jobs lane rule: `jobs.secrets` lists credential **refs** (`env:NAME`,
`cloud:<provider>`, ...), not names. With both opt-ins on, the two sandbox
credential resolvers (the Jobs lane: `resolve_sandbox_credentials` and
`resolve_test_target_credentials`) hand out only those refs for that verify. A
policy that lists `ci` but not `jobs` (or lists `jobs` with no secrets) means
they give no Jobs credentials.

**The agent environment.** The same refs and providers limit which broker
credentials `inject_task_credentials` adds to the environment of the agents
TFactory starts. With `TFACTORY_CI_NATIVE_LANE=1` an agent gets broker
credentials only inside a verify whose own policy lists them. Planner, generator
and QA agents therefore get none, even for a repository with a policy, and
repositories without a policy get none. Values the backend process already has
in its environment, and MCP server credentials, are not affected.

The limit on the two sandbox resolvers ends when no verify of that spec is still
running in the process (agent environments go back to getting nothing). Two
overlapping verifies of one spec can only narrow it (both allowlists are
intersected), so one of them may be denied a credential its own policy allows;
rerun it after the other finishes.

Fail-closed rule: with the flag on, the backend `GITHUB_TOKEN` must be able to
read every GitHub repository TFactory verifies; otherwise those runs get
`blocked` and no Jobs credentials. Token permissions: `actions: write`,
`actions: read`, `contents: read`.

The workflow must be on the default branch, and `run-name` must contain the
`candidate_sha` input so TFactory can check the run is for that commit:

```yaml
# .github/workflows/factory-verify.yml on the default branch
name: factory-verify
run-name: factory-verify ${{ inputs.candidate_sha }}
on:
  workflow_dispatch:
    inputs:
      candidate_sha:
        description: Commit to verify
        required: true
        type: string
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    environment: factory-verify   # protection rules decide who may run
    steps:
      - uses: actions/checkout@v4
        with:
          ref: ${{ inputs.candidate_sha }}
          persist-credentials: false
      - run: make test-junit      # writes junit.xml
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: junit
          path: junit.xml
```

## Workload-identity federation (#74)

Instead of a long-lived secret, mint **short-lived scoped** creds from an OIDC
token. Configure a `wif` block in `~/.tfactory/credentials.json`:

```json
{ "wif": { "aws": { "role_arn": "arn:aws:iam::123:role/tfactory",
                    "token_file": "/var/run/secrets/oidc/token",
                    "duration_seconds": 3600 } } }
```

`resolve_cloud("aws")` then runs STS `AssumeRoleWithWebIdentity` and returns
short-lived `AWS_ACCESS_KEY_ID`/`SECRET`/`SESSION_TOKEN`. The broker caches them
with their TTL and **re-mints automatically** as they near expiry. GCP Workload
Identity Federation and Azure federated tokens are routed but not yet
implemented. Module: `tfactory_secrets/wif.py`.

# Security hardening — TFactory test pipeline

> Epic #232 / #242. Living checklist for keeping the test pipeline bullet-proof.

TFactory runs generated code against real targets and can write to repos, so its
attack surface is the sandbox, the egress path, the inbound webhook, and the
commit/PR side-effects. This guide records the controls in place and the review
checklist.

## Controls in place

### Sandbox (Executor)
- `tools/runners/docker_runner.py` runs tests with `--network=none` by default;
  only egress lanes (browser/api/integration/cloud) opt into `--network=bridge`.
- Code-under-test is mounted **read-only** (`/work:ro`); only `/scratch` is
  writable. The Docker socket is never mounted.
- Test-target credentials are materialised as ephemeral env/files, mounted
  read-only, and **wiped after the run** (`sandbox_credentials.py`).

### Egress / credentials
- `.tfactory.yml` `egress.enabled` must be true to declare `test_credentials`
  (fail-closed validation).
- Credential refs resolve via the broker (`env:` / `store:` / `vault:`); secrets
  are never inlined in generated tests or login fixtures (#107 / #235).

### Inbound handback webhook (#182, hardened #242)
- Gated by `APP_INBOUND_HANDBACK_ENABLED`; 404 when off.
- Shared-secret in `X-TFactory-Handback-Token`, compared with
  `hmac.compare_digest` (constant-time — no timing leak).
- **Rate-limited** per task (`FixedWindowLimiter`, 10/min) — a leaked secret
  can't drive unbounded re-fires; also bounded by `TFACTORY_HANDBACK_MAX_CYCLES`.
- Idempotency guard: an in-flight run returns `already_running` (no double-fire).

### Repo side-effects (Triager)
- Git commit + PR comment are **dry-run by default**; opt-in via
  `TFACTORY_TRIAGER_GIT_WRITE=1` / `TFACTORY_TRIAGER_PR_COMMENT=1`.
- **Optional GPG-signed commits** via `TFACTORY_TRIAGER_GIT_SIGN=1` (#242) —
  requires `user.signingkey` configured in git.
- No automatic pushes to remotes.

### Badges / facts (read-only outward)
- The public badge endpoint (`/api/badges/...`) and the Backstage emitter expose
  only aggregate counts (accept-rate / readiness), never test content.

## Portal administrators

Deployment-wide routes use one check, `require_deployment_admin`
(`apps/web-server/server/routes/project_authz.py`). It passes for:

- the shared token (`APP_API_TOKEN` or `~/.tfactory/.token`), while
  `APP_LEGACY_SHARED_TOKEN_FULL_ACCESS` is on (the default);
- local mode (`APP_DISABLE_AUTH`);
- with OIDC, an admin or owner of the default organization (`APP_OIDC_DEFAULT_ORG_SLUG`): map an
  IdP group to `admin` with `APP_OIDC_GROUP_TO_ROLE`. The account that created it stays owner;
- a local (password) account whose own `users.role` is `admin`.

No screen or route sets `users.role`. To make a local account an administrator, run this on the
portal database (default `~/.tfactory/data.db`, or `APP_DATABASE_URL`); it applies at once:

```sql
UPDATE users SET role = 'admin' WHERE lower(email) = lower('you@example.com') AND oidc_sub IS NULL;
```

Without OIDC and with `APP_LEGACY_SHARED_TOKEN_FULL_ACCESS` off, such an account is the only
administrator, so set one before turning the flag off.

Administrators alone may also:

- open, attach to or drive a terminal (a shell on the host), and type into a live agent console
  (project members can still watch it);
- register or repoint a project at a local path, scan or list host folders, and run `git init` or
  add a remote in a folder outside every project;
- use the host's own GitHub account: its user, repositories and organizations, creating a
  repository, and writing its token into a project;
- read the status of the host's CLI, Claude and GitHub logins.

An `acw_` API key counts as administrator only when its owner is an active administrator and the
key has the `admin` scope. `api:full` alone is not enough, because every REST key needs it. Only an
administrator may create a key with `admin`; for REST use give it `["api:full", "admin"]`. Keys made
before this change lose the administrator routes, so make new ones. A service key with no owner
never counts.

A key without `admin` may read its own organization, but not change organizations, members, roles
or API keys, erase an account, or read or export the audit log. A key is refused on every other
organization; creating an organization or erasing an account needs an `admin` key of the default
organization. Session logins and the shared token are not affected.

The Ollama and OpenAI-compatible model lists and the Ollama status use the address in the settings
(or the local default). Another address needs an administrator.

A portal request does not open a file that a link takes out of its project folder, clone or task
workspace (a project's folder and its own workspaces count as one place). It does not remove,
rename or create anything through such a link either; removing the link itself works. A project that links to
files elsewhere on the host gets an error for those files. Agent runs and other subprocesses are
not limited by this.

A cloned repository is checked out with `core.symlinks=false`, so a link in it cannot lead out of
the clone or into `.git`. A project that really uses links gets small text files (holding the link
target) instead. Links already present in clones made before this change stay; look for them.

**Not contained:** a project member who may start agent runs can still have code run as the server
user, and so read every deployment secret. This check does not stop that; it needs a separate
sandbox. Invite only people you would trust with the server.

The portal's own file writes and deletes are refused inside a `.git` folder or gitfile. Only an
administrator may take the slug of the OIDC default organization, and a stored git credential is
used only for a project of its own organization. A member of that organization can still send it
to a host of their choice.

Owning a personal organization does not count. `POST /api/auth/register` needs an administrator:
send the shared token to create the first account.

## Review checklist (run each release)
- [ ] No new lane runs with `--network=bridge` unless it genuinely needs egress.
- [ ] No new code path mounts the Docker socket or writes outside `/scratch`.
- [ ] Every new secret flows through the broker; none logged (sink redaction).
- [ ] New inbound endpoints are gated + authenticated + rate-limited, with
      constant-time secret comparison.
- [ ] New repo side-effects honour the dry-run-by-default policy.
- [ ] Base-image CVEs triaged (e.g. #218); runner images rebuilt.

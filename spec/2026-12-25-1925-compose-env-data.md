---
status: approved
issue: 1925
intent: intent/2026-12-25-1925-compose-env-data.md
---

# Spec: compose .env and data folder ownership

## Design

All in `docker-compose.yml`, service `app`. Decided by the manager on the owner's
pre-approval of 2026-12-23.

- `env_file`: `.env` with `required: false`, so no `.env` is fine. Needs Docker
  Compose 2.24.0 or podman-compose 1.2.0.
- `environment` wins over `env_file`. It pins what must match the port mapping,
  volume and image: `HOME`, `APP_HOST`, `APP_PORT=3102`, `APP_DEBUG=false`,
  `APP_PROJECTS_DATA_DIR`, `APP_BACKEND_PATH`, `TFACTORY_WORKSPACE_ROOT` and
  `PROJECT_WORKSPACE_ROOT` (both at their defaults under the volume, so a host
  path left in `.env` cannot move workspaces off it).
- `command`: a short `sh` script. If `/home/nonroot/.tfactory` is not writable,
  print the one `docker run ... chown` command and exit 1. Else `exec` the
  Dockerfile's `CMD`. The host path in the printed command is filled in by compose.
- `APP_CORS_ORIGINS` now reaches the app, and today a comma-separated or empty
  value crashes the server: pydantic-settings JSON-decodes list fields before the
  validator. `config.py` marks the field `NoDecode` and the validator parses both
  forms (AIFactory's shape). `pydantic-settings>=2.7.0`. Empty means no
  cross-origin, the closed choice.
- `.env.example` puts no comment after an empty value: Docker Compose passes
  `KEY=  # text` on as the value `# text`. The comments move to the line above.
- `data/` is added to `.dockerignore` and `/data/` to `.gitignore`, because the
  folder holds the token and the database.
- Docs say that `.env` now applies, and `ContainerAPP.md` loses its false
  statements (base image, user, venv, data folder, `down -v`).

## Alternatives rejected

- A root `data-init` service that runs `chown`: it re-owns the user's files by
  itself, and it needs the app image before `app` has built it (AIFactory review).
- A named volume: an existing `./data` would no longer be used, so data seems lost.
- Running the app as the host user or as root: weakens the security context and
  differs between Docker and Podman.
- A list of forwarded names under `environment`: it goes stale.

## Risks

- Lines in an old `.env` start to apply on upgrade: a new token, a refused start
  (`APP_DISABLE_AUTH`, incomplete KMS) or another database (`DATABASE_URL`).
  Named in the changelog and `ContainerAPP.md`.
- An old `.env` copied from `.env.example` may hold `KEY=  # text` lines. Docker
  Compose now sets `KEY` to the text, so an empty `APP_JWT_SECRET` line would sign
  tokens with public text. The changelog and `ContainerAPP.md` say to remove the
  comments; no code check.
- Secrets in `.env` are now in the container environment, where agent processes
  may see them, subject to the backend's existing environment stripping. This is
  what the file always claimed to do.
- Provider API keys and base URLs in an old `.env` now reach the agents, which
  may use and bill them. Named in the changelog and `ContainerAPP.md`.
- `APP_CORS_ORIGINS=*` in comma form now loads instead of crashing, the same as
  `["*"]` today. No wildcard guard change here.
- A `TFACTORY_DATA_DIR` starting with `~` prints a command that does not work (it
  changes nothing). The docs say to use a full or `./` path.
- Compose older than 2.24.0 rejects the file.
- A writable folder with root-owned files inside is not detected; the docs give
  the same command for `PermissionError`.

## Verification

- O1: `tests/test_compose_file.py`, including the CORS forms and the
  `.env.example` comment check; `docker compose config --quiet` with and without `.env` (without `--quiet` it prints
  the secrets); post-merge start.
- O2: `tests/test_compose_file.py` runs the script on an unwritable folder.
- O3: the same file: one service, no `entrypoint`, uid 65532,
  no `chown` outside the printed text.
- O4: post-merge start with Docker and Podman.

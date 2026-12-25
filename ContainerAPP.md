# TFactory Docker Container - Test & Deploy Steps

## Build & Run

```bash
cd <your-clone-dir>          # the directory you cloned TFactory into

# Build and start (clean)
sudo docker compose down -v && sudo docker compose build && sudo docker compose up -d

# Start (no rebuild)
sudo docker compose up -d
```

## Access

- **URL:** `http://localhost:${HOST_PORT:-3102}`
- **Token:** `APP_API_TOKEN` from `.env` if set. Otherwise it is generated on the
  first run; retrieve it with:

```bash
sudo docker exec tfactory cat /home/nonroot/.tfactory/.token
```

## Data folder

`./data` (or `TFACTORY_DATA_DIR`) holds the token and database, and uid 65532
must be able to write it. On Linux a missing folder is created owned by root (or
by your user with rootless Docker or Podman). The app then stops with
`TFactory cannot start: ...` and `unless-stopped` retries it. Run this once
next to `docker-compose.yml`
(use `podman run` with Podman; add `sudo` if you started the stack with `sudo`;
replace `./data` with your `TFACTORY_DATA_DIR` if you set it, the log message
already has it filled in). Give `TFACTORY_DATA_DIR` as a full or `./` path:
compose expands `~` for the mount but not in the command. Do the same if the logs show
`PermissionError` under the data folder. It changes the owner and deletes nothing:

```bash
docker run --rm --user 0 -v "./data:/d" --entrypoint chown tfactory:local -R 65532:65532 /d
```

## Useful Commands

```bash
# Check container status
sudo docker compose ps

# View logs (last 30 lines)
sudo docker logs tfactory --tail 30

# Follow logs in real time
sudo docker logs tfactory -f

# Shell into container (as uid 65532)
sudo docker exec -it tfactory bash

# Shell as root
sudo docker exec -it -u root tfactory bash

# Check Claude Code CLI inside container
sudo docker exec tfactory bash -l -c "claude --version"
```

## Stop & Clean Up

```bash
# Stop container (keeps the data folder)
sudo docker compose down

# Also remove named volumes (the data folder stays; delete it for a full reset)
sudo docker compose down -v

# Remove image too
sudo docker compose down -v --rmi all
```

## Environment Variables

Set them in `.env` next to `docker-compose.yml`; every value there is passed into
the container. With Docker Compose, single-quote a value that contains `$`;
podman-compose expands `${...}` even inside quotes. `apps/backend/.env` and
`apps/web-server/.env` are not read. Do not set `PATH`.

`docker-compose.yml` sets `HOME`, `APP_HOST`, `APP_PORT`, `APP_DEBUG`,
`APP_PROJECTS_DATA_DIR`, `APP_BACKEND_PATH`, `TFACTORY_WORKSPACE_ROOT` and
`PROJECT_WORKSPACE_ROOT`; these win over `.env`.

Before upgrading, check an existing `.env`: its values were ignored before and
now apply. `APP_API_TOKEN` replaces the generated token. `APP_DISABLE_AUTH=true`
makes the server refuse to start unless `APP_ALLOW_INSECURE_AUTH=true` is set.
An incomplete KMS setting also stops it.
Under Docker Compose a line like `KEY=   # text`, as older `.env.example` files
had, sets `KEY` to `# text`: remove such comments. `DATABASE_URL` switches the database.
Provider API keys and base URLs in it now apply too, so agents may use them
and bill them. Key vars:

| Variable | Default | Description |
|----------|---------|-------------|
| `APP_API_TOKEN` | (auto-generated) | Auth token for login |
| `APP_CORS_ORIGINS` | localhost set | Allowed origins; replaces the defaults |
| `APP_DEFAULT_SHELL` | `/bin/bash` | Default terminal shell (the image has no `zsh`) |
| `APP_MAX_TERMINALS` | `20` | Max concurrent terminals |

## Architecture

- **Base image:** Chainguard (Wolfi), see `docker/base.Dockerfile`
- **Runtime user:** `nonroot` (uid 65532)
- **Python venv:** `/home/projects/MagesticAI/.venv`
- **Node.js:** Copied from the official Node image
- **Frontend:** Pre-built static files served from `apps/web-server/static/`
- **Data directory:** `/home/nonroot/.tfactory/` (bind mount of `./data`)

## Onboarding Flow

1. Login with token
2. Onboarding wizard launches automatically
3. Install Claude Code CLI (installs Node.js via fnm if needed, then `npm install -g @anthropic-ai/claude-code`)
4. Configure OAuth: runs `claude setup-token` in embedded terminal, auto-detects token from output
5. Add a project (default browse path: `/home`)

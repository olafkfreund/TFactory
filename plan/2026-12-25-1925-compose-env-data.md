---
status: approved
issue: 1925
spec: spec/2026-12-25-1925-compose-env-data.md
tiers:
  1: "heavy — deployment file, secrets now reach the container"
  2: "heavy — CORS origin allowlist, a security setting"
  3: "standard — documentation over the light size limit, checked by reading against the code"
reviewers:
  - agy (plan)  # steps 1 and 2 are heavy
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1925-compose-env-data.md
  - spec/2026-12-25-1925-compose-env-data.md
  - plan/2026-12-25-1925-compose-env-data.md
  - docker-compose.yml
  - tests/test_compose_file.py
  - .dockerignore
  - .gitignore
  - apps/web-server/server/config.py
  - apps/web-server/requirements.txt
  - .env.example
  - ContainerAPP.md
  - docs/environment-reference.md
  - CHANGELOG.md
dependencies: []
---

# Plan: compose .env and data folder ownership (#1925)

`docker-compose.yml` never passes `.env` to the app, and on a fresh Linux host a
root-owned `./data` ends in a traceback and a restart loop. The AIFactory fix
(branch `fix/2506-compose-env`) is copied here. A tried diff is at
`/tmp/claude-1000/s/816111508701/scratchpad/wave4/tf1925.patch`; the steps below
are complete without it.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- `env_file` `.env` with `required: false` (Docker Compose 2.24.0 or newer,
  `podman-compose` 1.2.0 or newer).
- `HOME=/home/nonroot`, `APP_HOST=0.0.0.0`, `APP_PORT=3102`, `APP_DEBUG=false`,
  `APP_PROJECTS_DATA_DIR=/home/nonroot/.tfactory` and
  `APP_BACKEND_PATH=/home/projects/MagesticAI/apps/backend` are fixed in
  `environment`, which wins over `.env`.
- `TFACTORY_WORKSPACE_ROOT=/home/nonroot/.tfactory` and
  `PROJECT_WORKSPACE_ROOT=/home/nonroot/.tfactory/workspaces` are fixed there
  too. They equal the defaults under that `HOME`, so no install changes, and a
  host path left in `.env` cannot move workspaces off the volume.
- Keep the `./data` bind mount. No extra service: `app.command` stops with the one
  `chown` command when the folder is not writable, else execs the Dockerfile
  `CMD`. The stack never changes an owner itself.
- The printed command mounts `${TFACTORY_DATA_DIR:-./data}`, filled in by compose,
  inside a quoted heredoc.
- `data/` stays out of the image build context and out of git.
- `APP_CORS_ORIGINS` must load from the environment in comma and JSON form, as on
  AIFactory: `NoDecode` (needs `pydantic-settings` 2.7.0) and `json.loads` in the
  validator. An empty value gives `[]`, no cross-origin, and never a crash.
- No wildcard guard change for `APP_CORS_ORIGINS` in this task.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 `.env` reaches the app, and is optional | `tests/test_compose_file.py` (also the three `APP_CORS_ORIGINS` forms); `docker compose config --quiet` with and without `.env` | pre-merge |
| O2 a clear stop, not a traceback, on an unwritable data folder | `tests/test_compose_file.py` runs the script and compares the command with `ContainerAPP.md` | pre-merge |
| O3 no file is re-owned without the user | `tests/test_compose_file.py`: only the `app` service, no `chown` outside the printed text | pre-merge |
| O4 a real start with Docker and Podman, with a `.env` value | Post-merge 1 to 3 | post-merge |

## Steps

1. `docker-compose.yml`, `tests/test_compose_file.py` (new), `.dockerignore`,
   `.gitignore`, `ContainerAPP.md`: add the test first (8 tests: `env_file`, the pinned values, the
   ignore lines, the script on a writable and an unwritable `tmp_path`, the
   printed command's mount and its copy in `ContainerAPP.md`, no own `chown`,
   no `entrypoint`, `user` stays `65532:65532`,
   `exec` equals the Dockerfile `CMD`) and see it fail. Then on `app` add
   `env_file`, the pinned `environment` entries and `command: [sh, -c, <script>]`:
   `d=/home/nonroot/.tfactory; if ! [ -w "$$d" ]` then a `cat <<'EOF'` message
   ending with
   `docker run --rm --user 0 -v "${TFACTORY_DATA_DIR:-./data}:/d" --entrypoint chown tfactory:local -R 65532:65532 /d`
   and `exit 1`; else `exec /home/projects/MagesticAI/.venv/bin/python -m server.main`.
   Update the header comments. Keep `user`, `cap_drop`, `restart`. Add `data/` to
   `.dockerignore` and `/data/` to `.gitignore`. In `ContainerAPP.md` add a "Data
   folder" section with the same `chown` command as the script, on its own line,
   and the `~` note (the test compares it).
   → verify by `pytest tests/test_compose_file.py` and `docker compose config --quiet`.
   Deps: none
   Traps: the `exec` line must equal the Dockerfile's last `CMD`; only the path
   in the printed command uses a single `$`; `docker compose config` with a real
   `.env` prints its values, so use `--quiet`; start no container. The test's
   unwritable case is skipped as root.
   Skills: none
2. `apps/web-server/server/config.py`, `apps/web-server/requirements.txt`,
   `tests/test_compose_file.py`: add `test_cors_value_from_env_file_loads` (comma,
   JSON, empty) and see the comma and empty cases fail. Then annotate
   `CORS_ORIGINS` as `Annotated[list[str], NoDecode]`, return
   `json.loads(stripped)` for the `[` form, and require `pydantic-settings>=2.7.0`.
   → verify by `pytest tests/test_compose_file.py apps/web-server/tests/test_ws_token_prefers_header.py apps/web-server/tests/test_oauth_result_page_target_origin.py apps/web-server/tests/test_pydantic_credential_repr.py`.
   Deps: 1
   Traps: with `NoDecode`, returning the raw JSON string fails validation.
   Skills: none
3. `.env.example`: every value is passed in, except that the eight pinned names
   (listed there) win; single-quote `$` is for Docker Compose only, because
   podman-compose expands `${...}` even inside quotes (say so in `ContainerAPP.md`
   too); do not set `PATH`,
   no `zsh`, `apps/*/.env` are not read, `APP_CORS_ORIGINS` replaces the
   defaults and an empty value allows none, `TFACTORY_DATA_DIR` takes a full or `./`
   path, not `~`. Add `test_env_example_has_no_comment_after_an_empty_value`, see
   it fail, then move every comment that follows an empty value to the line above:
   Docker Compose passes `KEY=  # text` on as the value `# text` (an uncommented
   `APP_JWT_SECRET` would sign tokens with public text). `docs/environment-reference.md`: the `APP_CORS_ORIGINS` row, and
   under "How to set variables" say what compose pins. `ContainerAPP.md`: token
   line,
   "Environment Variables" (pinned names, check `.env` before upgrading, also for
   `KEY=  # text` lines, table
   without the pinned names, provider keys and base URLs now apply and may bill), correct "Architecture" (Wolfi, `nonroot` 65532,
   `/home/projects/MagesticAI/.venv`, `/home/nonroot/.tfactory`) and the
   `down -v` comments. `CHANGELOG.md`: `## Unreleased`, `### Fixed`, with the provider-key, CORS and
   `pydantic-settings` notes, and the `KEY=  # text` warning.
   → verify by reading against `apps/web-server/server/config.py`, `paths.py`,
   `database/engine.py`, `crypto/kms/__init__.py`, `Dockerfile` and
   `docker-compose.yml`, and `pytest tests/test_compose_file.py tests/test_verify_job_settings.py`.
   Deps: 2
   Traps: never put a secret value in the files.
   Skills: none

## Post-merge

1. On a fresh clone on Linux with no `data/`, and `.env` holding only
   `APP_MAX_TERMINALS=7`, run `docker compose up -d --build`. The logs show the
   message. Run the printed command; the app then starts by itself,
   `curl -fsS http://localhost:3102/api/health` succeeds and
   `docker compose exec app printenv APP_MAX_TERMINALS` prints `7`.
2. The same with `podman-compose up -d --build` (rootless).
3. Upgrade of an existing install: note the data folder's owner, update, run
   `docker compose up -d --build`. The owner is unchanged, the old token works and
   the projects are still listed.

## Tests

- `pytest tests/test_compose_file.py` → 12 passed (11 fail without the fix; the JSON CORS
  case passes on both). The no-`chown` guard fails there only because the old file
  has no `command` to read; its service, `entrypoint` and `user` checks already hold.
- `pytest` on the root tests that name compose, `.env.example`, `.dockerignore`,
  `.gitignore`, `ContainerAPP.md`, `environment-reference`, CORS or `Settings`, and
  the three web-server tests that read settings → all pass.
- `docker compose config --quiet` → no output, with and without `.env`.

## Rollback

Revert the commit. A comma-separated or empty `APP_CORS_ORIGINS` crashes a native
start again, as before. No data step is needed: a folder owned by uid 65532 stays
right for the old file. `.env` values stop reaching the app again, so a token set
by `APP_API_TOKEN` falls back to `.token`, and credentials saved with a
`KMS_FERNET_KEY` from `.env` cannot be read until the key is set another way.

## Deviations

## Evidence

- 1 red: `pytest tests/test_compose_file.py` on dev → 11 failed, 1 passed
- 1: `pytest tests/test_compose_file.py` → 12 passed
- 1: `docker compose config --quiet` without a .env file, and with .env.example copied to .env → exit 0 both times
- 2 red: `pytest tests/test_compose_file.py` on dev → 11 failed, 1 passed
- 2: `pytest -n 4` on the related tests → 4117 passed, 1 failed (test_real_create_then_reap, needs a real terminal multiplexer session)
- 3: CHANGELOG.md
- 3: `pytest tests/test_compose_file.py tests/test_verify_job_settings.py` → 15 passed
- O1: `pytest tests/test_compose_file.py` → passed within the 12
- O2: `pytest tests/test_compose_file.py` → passed within the 12
- O3: `pytest tests/test_compose_file.py` → passed within the 12

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 [blocker] Step 1's test needs the chown command in ContainerAPP.md, which only Step 3 added => fixed (plan/2026-12-25-1925-compose-env-data.md: Step 1 now lists ContainerAPP.md and adds the "Data folder" section; Step 3 no longer does)
- agy-plan r1 F2 spec runs docker compose config without --quiet, which prints secrets => fixed (spec/2026-12-25-1925-compose-env-data.md, Verification O1)
- agy-plan r1 F3 test count is wrong and Step 2 names only two of the three web-server settings tests => fixed (plan/2026-12-25-1925-compose-env-data.md: Step 2 names test_pydantic_credential_repr.py too). The count part is rejected: on the old code the no-chown guard fails too, because it stops at KeyError 'command'; the plan's Tests section says so and now reads 12 passed, 11 failing without the fix
- agy-plan r1 F4 the reason for not pinning TFACTORY_WORKSPACE_ROOT is false => fixed (docker-compose.yml pins it and PROJECT_WORKSPACE_ROOT at their defaults; tests/test_compose_file.py, spec, plan, .env.example, ContainerAPP.md, CHANGELOG.md and docs/environment-reference.md agree)
- agy-diff r1: 2 findings
- agy-diff r1 F1 the compose config and job settings runs are not in Evidence => fixed (plan/2026-12-25-1925-compose-env-data.md)
- agy-diff r1 F2 a test can write token files in the home folder => fixed (tests/test_compose_file.py)

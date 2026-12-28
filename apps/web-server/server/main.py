"""
Magestic AI Web Server - FastAPI Application.

Main entry point for the web server that provides:
- REST API for project/task management
- WebSocket endpoints for real-time streaming
- Static file serving for the React SPA
"""

import asyncio
import contextlib
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.status import HTTP_404_NOT_FOUND, HTTP_500_INTERNAL_SERVER_ERROR

from . import env_bootstrap  # noqa: F401  — loads .env into os.environ first
from .auth import TokenAuthMiddleware
from .config import get_settings
from .crypto.kms import enforce_kms_safety
from .database.engine import init_db
from .fs_guard import Refused, RequestFsGuard
from .logging_config import setup_logging
from .routes import (
    api_keys,
    audit,
    auth_routes,
    auto_fix,
    capabilities,
    cloud,
    context,
    coverage,
    email,
    execution,
    files,
    git,
    git_credentials,
    git_updates,
    github,
    github_auth,
    mcp,
    notifications,
    organizations,
    portal_tests,
    projects,
    provider_runtimes,
    regression,
    search,
    skills,
    specs,
    target_credentials,
    tasks,
    tasks_clarifications,
    tasks_logs,
    tasks_plan,
    tasks_views,
    tasks_worktree,
    terminal,
    visual_inspection,
    well_known,
)
from .routes import cli_accounts as cli_accounts_routes
from .routes import llm_endpoints as llm_endpoints_routes
from .routes import logs as logs_routes
from .routes import mcp_copilot as mcp_copilot_routes
from .routes import settings as settings_routes
from .routes import settings_api_profiles as settings_api_profiles_routes
from .routes import settings_claude_profiles as settings_claude_profiles_routes
from .routes import settings_llm_providers as settings_llm_providers_routes
from .services.skills_service import init_skills_service
from .websockets import events as events_ws
from .websockets import logs as logs_ws
from .websockets import progress as progress_ws
from .websockets import terminal as terminal_ws

# v3.0.2 — logging is configured INSIDE create_app() (was at module
# level until v3.0.1). Module-level setup_logging() was an import-
# side-effect that clobbered pytest's caplog handler whenever this
# module was imported during a test session, breaking ~7 unrelated
# stdlib-logging tests. Moving the call inside the factory means
# importing this module is a pure operation.
logger = logging.getLogger(__name__)

# Errors that mean the code is wrong, not that the environment is (#918). A
# startup hook may legitimately fail to import its backend module in dev/test,
# or fail transiently against the DB — those are worth continuing through. A
# NameError or AttributeError means the block has never once executed, and
# continuing through it is how #774 and #742 stayed dead in a "healthy" pod for
# an entire image generation. ImportError stays out: absent-backend is by design.
_STARTUP_BUGS = (NameError, AttributeError)


async def _sweep_scratches_daily() -> None:
    """Remove stale ``_nixrun-*`` copies from the volumes, at start and daily (#1947)."""
    _add_backend_to_path()
    while True:
        try:
            # Late imports: apps/backend is on sys.path only after the call above.
            from agents.liveness_sweep import default_workspace_root  # noqa: PLC0415
            from agents.nix_env import sweep_leftover_scratches  # noqa: PLC0415

            from .services.project_workspace_service import (  # noqa: PLC0415
                workspace_root,
            )

            await asyncio.to_thread(
                sweep_leftover_scratches, workspace_root(), default_workspace_root()
            )
        except Exception:  # housekeeping must not stop the loop
            logger.exception("#1947 scratch sweep failed (continuing)")
        await asyncio.sleep(24 * 3600)


def _add_backend_to_path() -> None:
    """Put apps/backend on ``sys.path`` so ``agents.*`` is importable.

    One helper rather than the three hand-copies this replaced (#918). Two of
    those copies had inlined the body but not its ``import sys``, so every
    ``sys.path`` reference inside ``lifespan`` raised ``NameError`` — swallowed
    by the surrounding handler, which is why #774 and #742 had never once run in
    a deployed image while the pod reported healthy.
    """
    import sys  # noqa: PLC0415 - kept local, as the three call sites had it

    backend_path = Path(__file__).resolve().parents[2] / "backend"
    if str(backend_path) not in sys.path:
        sys.path.insert(0, str(backend_path))


def _import_verify_dispatch():
    """Import the backend ``agents.verify_dispatch`` module, or None on failure.

    The verify control/execution split (#466) lives in apps/backend, which isn't
    always on the web-server's import path; add it explicitly (the canonical
    server pattern, see services/agent_service.py + background/completion_relay).
    Returns None when the module can't be imported (dev/test) so the lifespan
    degrades gracefully to the in-pod default.
    """
    _add_backend_to_path()
    try:
        from agents import verify_dispatch  # noqa: PLC0415 - lazy by design

        return verify_dispatch
    except Exception:  # noqa: BLE001 - optional; in-pod default still works
        logger.debug(
            "verify_dispatch import failed; in-pod verify default", exc_info=True
        )
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup/shutdown."""
    # Every serving process (also a uvicorn reload worker): same-uid agents must not read
    # our secrets via /proc/<pid>/environ. Fails closed (Factory#3737).
    from core.process_hardening import require_non_dumpable  # noqa: PLC0415

    require_non_dumpable()
    settings = get_settings()

    # Startup
    logger.info("Starting TFactory Web Server...")

    # Security guard (#358): refuse to boot an unauthenticated control plane
    # on a non-loopback host (DISABLE_AUTH injects a default admin per request).
    settings.assert_safe_auth_binding()

    logger.info(f"Backend path: {settings.BACKEND_PATH}")
    logger.info(f"Projects data dir: {settings.PROJECTS_DATA_DIR}")

    # Ensure data directory exists
    Path(settings.PROJECTS_DATA_DIR).mkdir(parents=True, exist_ok=True)

    # Auto-configure autoBuildPath if the backend directory exists
    # (enables project initialization without manual settings configuration)
    backend_path = Path(settings.BACKEND_PATH)
    if backend_path.exists():
        from .routes.settings import load_app_settings, save_app_settings

        app_settings = load_app_settings()
        if not app_settings.autoBuildPath:
            app_settings.autoBuildPath = str(backend_path)
            save_app_settings(app_settings)
            logger.info(f"Auto-configured autoBuildPath: {backend_path}")

    # Initialize database (creates tables if needed)
    await init_db()

    # Initialize skills service singleton once at startup
    init_skills_service()
    logger.info("SkillsService initialized")

    # Multi-replica safety (#1599): publish THIS process's heartbeat synchronously
    # before any reconcile or stage can run, so a peer never sees an owner stamp
    # without a heartbeat; renewal runs as its own task (cancelled at shutdown,
    # after the wait for own stages).
    app.state.instance_tasks = []
    try:
        _add_backend_to_path()
        from agents.liveness_sweep import beat  # noqa: PLC0415

        beat()
    except Exception:  # without a heartbeat this process stamps no owner (legacy rule)
        logger.exception("#1599 first instance heartbeat failed (loop will retry)")
    from .background.instance_heartbeat import heartbeat_loop  # noqa: PLC0415

    app.state.instance_tasks.append(
        asyncio.create_task(heartbeat_loop(settings.INSTANCE_HEARTBEAT_SECONDS))
    )

    # Inline-orphan startup reconcile (#774): the planner/gen_functional stages
    # run in THIS process, not a Job, so a roll mid-generation strands a spec at
    # `planning`/`generating` with nothing for the #767 reaper to see. On boot,
    # once this pod holds the (RWO) workspaces volume the prior holder is gone,
    # so any spec still in an inline stage is orphaned — fail it loudly. ON by
    # default; disable with APP_INLINE_ORPHAN_RECONCILE_ENABLED=0.
    if settings.INLINE_ORPHAN_RECONCILE_ENABLED:
        try:
            _add_backend_to_path()
            from agents.liveness_sweep import reconcile_inline_orphans

            failed = await asyncio.to_thread(reconcile_inline_orphans)
            if failed:
                logger.warning(
                    "#774 startup reconcile: failed %d spec(s) stranded in an "
                    "inline stage by a control-plane restart: %s",
                    len(failed),
                    [f"{d.name}({prior})" for d, prior in failed],
                )
            else:
                logger.info("#774 startup reconcile: no stranded inline specs")
        except _STARTUP_BUGS:
            logger.exception("#774 startup reconcile is broken — refusing to boot")
            raise
        except Exception:  # noqa: BLE001 — a reconcile error must not block boot
            logger.exception("#774 startup reconcile failed (continuing)")

    if settings.INLINE_ORPHAN_RECONCILE_ENABLED:
        from .background.instance_heartbeat import reconcile_loop  # noqa: PLC0415

        app.state.instance_tasks.append(
            asyncio.create_task(reconcile_loop(settings.INSTANCE_HEARTBEAT_SECONDS * 2))
        )

    # Interrupted-build reconcile (#1368): a build subprocess killed by a restart
    # leaves its phase `active` in task_logs.json, pinning the task at
    # in_progress. Close those phases as failed. Shares the #774 flag. Skipped
    # while another replica is alive (#1599): its builds are live.
    if settings.INLINE_ORPHAN_RECONCILE_ENABLED and not _other_replica_alive():
        try:
            from .routes.tasks import reconcile_interrupted_builds  # noqa: PLC0415

            closed = await asyncio.to_thread(reconcile_interrupted_builds)
            if closed:
                logger.warning(
                    "#1368 startup reconcile: closed interrupted build phase(s) "
                    "in %d task(s): %s",
                    len(closed),
                    [f"{spec_id}({','.join(phases)})" for spec_id, phases in closed],
                )
            else:
                logger.info("#1368 startup reconcile: no interrupted build phases")
        except _STARTUP_BUGS:
            logger.exception("#1368 startup reconcile is broken — refusing to boot")
            raise
        except Exception:  # a reconcile error must not block boot
            logger.exception("#1368 startup reconcile failed (continuing)")

    # A run that died with the last server still holds its admission place
    # (#1956). In the background: on a rolling update the old pod still beats.
    if settings.INLINE_ORPHAN_RECONCILE_ENABLED:
        app.state.dead_places_task = asyncio.create_task(
            _release_dead_places(settings.INSTANCE_HEARTBEAT_SECONDS)
        )

    # Worktree GC (#742): reclaim the per-spec git worktree of terminal specs so
    # they don't accumulate on the workspaces PVC (#781). ON by default; disable
    # with APP_WORKTREE_GC_ENABLED=0.
    if settings.WORKTREE_GC_ENABLED:
        try:
            _add_backend_to_path()
            from agents.liveness_sweep import gc_terminal_worktrees

            reclaimed = await asyncio.to_thread(gc_terminal_worktrees)
            if reclaimed:
                logger.info(
                    "#742 worktree GC: reclaimed %d terminal-spec worktree(s)",
                    len(reclaimed),
                )
        except _STARTUP_BUGS:
            logger.exception("#742 worktree GC is broken — refusing to boot")
            raise
        except Exception:  # noqa: BLE001 — a GC error must not block boot
            logger.exception("#742 worktree GC failed (continuing)")

    # Scratch copies left by killed lane runs (#1947): at start, then daily.
    app.state.instance_tasks.append(asyncio.create_task(_sweep_scratches_daily()))

    # Follow delegated tasks with no page open (#1979).
    from .services import delegation_tracker  # noqa: PLC0415

    app.state.instance_tasks.append(
        asyncio.create_task(delegation_tracker.follow_loop())
    )

    # Liveness watchdog driver (#95): periodically flag silent stages as
    # `stalled`. OFF by default; opt in with APP_LIVENESS_SWEEP_ENABLED.
    app.state.liveness_sweep_task = None
    if settings.LIVENESS_SWEEP_ENABLED:
        from .background.liveness_sweep import liveness_sweep_loop

        app.state.liveness_sweep_task = asyncio.create_task(
            liveness_sweep_loop(
                settings.LIVENESS_SWEEP_INTERVAL_SECONDS,
                settings.LIVENESS_SWEEP_DEADLINE_SECONDS,
            )
        )
        logger.info(
            "Liveness sweep enabled (every %ss, deadline %ss)",
            settings.LIVENESS_SWEEP_INTERVAL_SECONDS,
            settings.LIVENESS_SWEEP_DEADLINE_SECONDS,
        )

    # Outbox relay driver (#281): completion events at-least-once to CFactory,
    # opt in with APP_COMPLETION_RELAY_ENABLED. It always runs for the
    # hand-backs AIFactory could not take yet (#1903).
    from .background.completion_relay import completion_relay_loop

    app.state.completion_relay_task = asyncio.create_task(
        completion_relay_loop(
            settings.COMPLETION_RELAY_INTERVAL_SECONDS,
            settings.COMPLETION_RELAY_ENABLED,
        )
    )
    if settings.COMPLETION_RELAY_ENABLED:
        logger.info(
            "Completion relay enabled (every %ss)",
            settings.COMPLETION_RELAY_INTERVAL_SECONDS,
        )

    # RFC-0016/0017 (#466) control/execution split: when verifies run as k8s Jobs
    # (TFACTORY_VERIFY_EXEC=kubejob), the control plane reconciles by polling
    # Postgres for the terminal rows the Jobs wrote + reaps vanished/deadline
    # Jobs on an interval, so a missed completion event never strands a verify.
    # Off by default — no-op for the in-pod path (loop only starts on kubejob).
    app.state.verify_reconcile_stop = None
    app.state.verify_reconcile_task = None
    _vd = _import_verify_dispatch()
    if _vd is not None and _vd.verify_exec_mode() == "kubejob":
        vr_stop = asyncio.Event()
        app.state.verify_reconcile_stop = vr_stop
        app.state.verify_reconcile_task = asyncio.create_task(
            _vd.reconcile_and_reap_loop(
                stop=vr_stop, publish_completion=settings.COMPLETION_RELAY_ENABLED
            )
        )
        logger.info(
            "RFC-0016 #466 kubejob verify backend enabled — reconcile loop started"
        )
    else:
        logger.info("RFC-0016 #466 kubejob verify backend disabled (in-pod default)")

    yield

    # Shutdown
    if (places := getattr(app.state, "dead_places_task", None)) is not None:
        places.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await places
    # #1599: let this process's own inline stages finish (bounded by
    # SHUTDOWN_DRAIN_SECONDS, below the pod's grace period); the heartbeat task
    # keeps running meanwhile. Leftovers are failed with an accurate reason.
    try:
        _add_backend_to_path()
        from agents.gen_functional import DISPATCHING  # noqa: PLC0415
        from agents.liveness_sweep import drain_own_inline_stages  # noqa: PLC0415

        deadline = time.monotonic() + settings.SHUTDOWN_DRAIN_SECONDS
        with ThreadPoolExecutor(1) as own:  # dispatches can fill the shared one
            left = await asyncio.get_running_loop().run_in_executor(
                own,
                partial(
                    drain_own_inline_stages, timeout=settings.SHUTDOWN_DRAIN_SECONDS
                ),
            )
        if DISPATCHING:  # after the stages: one of them may have started it
            await asyncio.wait(
                [work for _, work in DISPATCHING.values()],
                timeout=max(0, deadline - time.monotonic()),
            )
        if left:
            logger.warning(
                "#1599 shutdown: failed %d inline stage(s) still running: %s",
                len(left),
                [d.name for d in left],
            )
    except Exception:  # never block shutdown
        logger.exception("#1599 shutdown wait failed")
    for t in getattr(app.state, "instance_tasks", []):
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            _ = await t

    vr_task = getattr(app.state, "verify_reconcile_task", None)
    if vr_task is not None:
        app.state.verify_reconcile_stop.set()
        try:
            await asyncio.wait_for(vr_task, timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            vr_task.cancel()

    sweep_task = getattr(app.state, "liveness_sweep_task", None)
    if sweep_task is not None:
        sweep_task.cancel()
        try:
            await sweep_task
        except asyncio.CancelledError:
            pass

    relay_task = getattr(app.state, "completion_relay_task", None)
    if relay_task is not None:
        relay_task.cancel()
        try:
            await relay_task
        except asyncio.CancelledError:
            pass

    logger.info("Shutting down Magestic AI Web Server...")


async def _release_dead_places(retry_seconds: float) -> None:
    """Once no peer replica is alive, release places held by dead runs (#1956)."""
    try:
        warned = False
        while _other_replica_alive():
            if not warned:
                logger.warning(
                    "#1956 another replica looks alive; dead runs keep their places "
                    "until it is gone"
                )
                warned = True
            await asyncio.sleep(retry_seconds)
        # Lazy imports, as in lifespan.
        from .services.agent_service import get_agent_service  # noqa: PLC0415
        from .services.job_state_store import release_dead_runs  # noqa: PLC0415

        released = await release_dead_runs(keep=get_agent_service().ran_here)
        if released:
            logger.warning(
                "#1956 startup reconcile: released the place of %d dead run(s): %s",
                len(released),
                released,
            )
    except Exception:  # a background task: log, never take the server down
        logger.exception("#1956 startup reconcile failed")


def _other_replica_alive() -> bool:
    """True when a peer replica's heartbeat is fresh (#1599); fail-safe to True."""
    try:
        _add_backend_to_path()
        from agents.liveness_sweep import other_instance_alive  # noqa: PLC0415

        return other_instance_alive()
    except Exception:  # unsure means assume a peer is live
        logger.exception("#1599 peer-liveness check failed; assuming a peer is live")
        return True


def _read_app_version() -> str:
    """Return the canonical package version.

    Reads ``apps/backend/__init__.py``'s ``__version__`` — that's the
    file bump-version.js updates on every release. We deliberately
    don't ``from apps.backend import __version__`` because the
    web-server's PYTHONPATH doesn't reliably include the repo root in
    every install layout (especially the container image). Reading
    the file via a relative path keeps it robust.
    """
    import re
    from pathlib import Path

    backend_init = Path(__file__).resolve().parents[2] / "backend" / "__init__.py"
    try:
        content = backend_init.read_text(encoding="utf-8")
        match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', content)
        if match:
            return match.group(1)
    except OSError:
        pass
    return "0.0.0-unknown"


# Prefixes under the catch-all mount that must keep a real 404 instead of the
# SPA shell. ``/api`` + ``/ws`` stay machine-readable for clients; the asset and
# schema paths must fail loudly, because a deploy that answers a missing hashed
# bundle with HTML is a much harder thing to see than a 404.
_NO_SPA_FALLBACK = ("/api", "/ws", "/assets", "/openapi.json", "/docs", "/redoc")


def _wants_spa_shell(path: str) -> bool:
    """True when a 404 under the catch-all mount should serve ``index.html``.

    The SPA owns its client-side routes (``/login``, ``/console/<project>/<spec>``),
    and before #878 the server handed none of them to the app: a direct GET
    returned FastAPI's JSON 404, so a task link could not be shared, bookmarked,
    or reloaded, and anything driving the portal by URL had to fake client-side
    navigation. A path is treated as a client route when it is not one of the
    server-owned prefixes and its last segment carries no file extension.
    """
    if any(path == p or path.startswith(f"{p}/") for p in _NO_SPA_FALLBACK):
        return False
    return "." not in path.rsplit("/", 1)[-1]


class SPAStaticFiles(StaticFiles):
    """StaticFiles for the SPA shell, mounted catch-all at ``/``.

    Three concerns beyond stock StaticFiles:

    1. Cache policy (SSO fix) — the SPA shell (index.html) MUST NOT be
       heuristically cached by the browser, or users keep running the
       previous build's JS after an upgrade (which is exactly how a fixed
       auth bug can look unfixed). Starlette's StaticFiles sends
       ETag/Last-Modified but no Cache-Control, which triggers browser
       heuristic caching of the shell. So: HTML responses -> ``no-cache``
       (store but always revalidate; cheap 304s); content-hashed assets
       under /assets/ -> long-lived immutable cache.

    2. Non-HTTP scopes (#670) — a Starlette ``Mount`` at ``/`` also matches
       ``websocket`` scopes, and stock ``StaticFiles.__call__`` asserts
       ``scope["type"] == "http"``. A websocket that matches no ``/ws/*``
       route falls through to this mount and would crash the ASGI app with
       an AssertionError on every connection attempt (flooding logs and
       breaking live task-status streaming). Reject non-HTTP scopes cleanly
       instead of asserting.

    3. History fallback (#878) — a client-side route has no file on disk, so
       stock StaticFiles 404s it. Serve the shell instead for anything
       :func:`_wants_spa_shell` recognises as a client route, and let React
       Router take it from there.
    """

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1000})
            return
        await super().__call__(scope, receive, send)

    async def get_response(self, path, scope):
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != HTTP_404_NOT_FOUND or not _wants_spa_shell(
                scope.get("path") or ""
            ):
                raise
            response = await super().get_response("index.html", scope)
        content_type = response.headers.get("content-type", "")
        if content_type.startswith("text/html"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif "/assets/" in (scope.get("path") or ""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings = get_settings()

    # v3.0.2 — stdlib logging configured here (was module-level
    # in v3.0.0/v3.0.1; see note at the top of this file).
    setup_logging(log_level="DEBUG" if settings.DEBUG else "INFO")

    # Epic #26 P6 (wired in v3.0.2) — structlog JSON-to-stdout logging.
    # Configured here so every log line emitted during create_app() +
    # lifespan startup is JSON-formatted from the very first event.
    # Idempotent: re-calling overrides the processor chain wholesale.
    from .observability import configure_structlog

    configure_structlog(level="DEBUG" if settings.DEBUG else "INFO")

    # Version comes from apps/backend/__init__.py — the canonical source
    # of truth that bump-version.js updates on every release. Reading it
    # at runtime avoids the v3.0.0/v3.0.1 drift where main.py's
    # hardcoded "1.0.0" lagged behind the actual package version.
    _app_version = _read_app_version()

    app = FastAPI(
        title="TFactory Web API",
        description="Web API for TFactory — self-hosted AI task management + agent orchestration",
        version=_app_version,
        lifespan=lifespan,
        docs_url="/docs" if settings.DEBUG else None,
        redoc_url="/redoc" if settings.DEBUG else None,
    )

    # Add CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Add token auth middleware
    app.add_middleware(TokenAuthMiddleware)

    # Epic #26 P3 — SessionMiddleware powers authlib's PKCE-verifier +
    # state round-trip between /api/auth/oidc/login and /callback. The
    # secret is the JWT secret (already a strong process secret).
    # Cookie is scoped to the OIDC routes via SameSite=Lax + HTTP-only.
    from starlette.middleware.sessions import SessionMiddleware

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.JWT_SECRET,
        session_cookie="aif_oidc_session",
        max_age=600,  # 10 min — enough to complete the OIDC redirect dance
        same_site="lax",
        https_only=False,  # operator's reverse-proxy adds Secure
    )

    # Epic #26 P6 (wired in v3.0.2) — CorrelationIdMiddleware. Added
    # LAST so it's the outermost layer: it sets the X-Request-ID
    # contextvar BEFORE TokenAuth runs (so 401-rejected requests still
    # carry the ID in their response, which auditors rely on to trace
    # failed auth attempts).
    from .observability import CorrelationIdMiddleware, install_httpx_propagation

    app.add_middleware(CorrelationIdMiddleware)
    app.add_middleware(RequestFsGuard)

    # A refused read or write is the caller's error, not a server fault. The
    # text is fixed: it names no path.
    @app.exception_handler(Refused)
    async def _refused(_request: Request, _exc: Exception) -> JSONResponse:
        detail = "Refused: the path is in .git or a link leaves its project"
        return JSONResponse({"detail": detail}, status_code=403)

    # Many routes turn any OSError into a 500; a refusal among them is a 403.
    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == HTTP_500_INTERNAL_SERVER_ERROR and isinstance(
            exc.__context__, Refused
        ):
            return await _refused(request, exc.__context__)
        return await http_exception_handler(request, exc)

    # Patch httpx clients to forward the correlation ID on outbound
    # calls. Idempotent.
    install_httpx_propagation()

    # Public capability manifest (RFC-0019 §3.4) — the entry point a discovering
    # agent hits before it holds a token, so it is unauthenticated by design. It
    # sits outside the /api prefix TokenAuthMiddleware guards, like the SPA
    # routes and /openapi.json. Mounted here, well ahead of the SPA catch-all at
    # "/", or StaticFiles would answer discovery with the app shell.
    app.include_router(well_known.router)
    # Per-commit coverage for CI (#851): the endpoint pr-review-tests.yml
    # has been calling since epic #277, which was never implemented.
    app.include_router(coverage.router)

    # Auth routes (prefix defined in router: /api/auth)
    app.include_router(auth_routes.router)

    # Epic #26 P3 — OIDC SSO routes (prefix defined in router: /api/auth/oidc).
    # Endpoints return 404 when APP_OIDC_ENABLED isn't set, so this is a
    # no-op for installations that haven't configured an IdP.
    from .routes import oidc_routes

    app.include_router(oidc_routes.router)

    # Organization routes (prefix defined in router: /api/orgs)
    app.include_router(organizations.router)

    # API key management (prefix defined in router: /api/keys)
    app.include_router(api_keys.router)

    # Git credentials for portal-managed clone auth (epic #82 PR-C)
    app.include_router(git_credentials.router)

    # Test-target credentials for "log in then test" (#107)
    app.include_router(target_credentials.router)

    # Provider runtime version manager (#121)
    app.include_router(provider_runtimes.router)
    app.include_router(regression.router)
    app.include_router(cloud.router)
    app.include_router(portal_tests.router)
    app.include_router(visual_inspection.router)

    # Audit log routes (prefix defined in router: /api/orgs)
    app.include_router(audit.router)

    # Epic #26 P5.3 — /api/audit/export streaming + P5.5 GDPR erasure.
    app.include_router(audit.export_router)
    from .routes import gdpr as gdpr_routes

    app.include_router(gdpr_routes.router)

    # Notification routes (prefix defined in router: /api/notifications)
    app.include_router(notifications.router)

    # Include API routers
    app.include_router(specs.router)
    app.include_router(projects.router, prefix="/api/projects", tags=["Projects"])
    app.include_router(tasks.router, prefix="/api/tasks", tags=["Tasks"])
    # Task clarification endpoints — extracted from tasks.py (#360); same prefix.
    app.include_router(tasks_clarifications.router, prefix="/api/tasks", tags=["Tasks"])
    # Task log endpoints — extracted from tasks.py (#360); same /api/tasks prefix.
    app.include_router(tasks_logs.router, prefix="/api/tasks", tags=["Tasks"])
    # Worktree endpoints — extracted from tasks.py (#360); same /api/tasks prefix.
    app.include_router(tasks_worktree.router, prefix="/api/tasks", tags=["Tasks"])
    # Plan-approval endpoints — extracted from tasks.py (#360); same prefix.
    app.include_router(tasks_plan.router, prefix="/api/tasks", tags=["Tasks"])
    # Read-view endpoints (qa-report/agent-console/plan-html) — #360; same prefix.
    app.include_router(tasks_views.router, prefix="/api/tasks", tags=["Tasks"])
    # Execution routes also under /api/tasks for frontend compatibility
    app.include_router(execution.router, prefix="/api/tasks", tags=["Task Execution"])
    # TFactory portal endpoints (Task 9 / #10) — read-only over the
    # TFactory workspace filesystem at ~/.tfactory/workspaces/.
    from .routes import tfactory_tasks as tfactory_tasks_routes

    app.include_router(
        tfactory_tasks_routes.router,
        prefix="/api/tfactory/tasks",
        tags=["TFactory Tasks"],
    )
    # Inbound AIFactory completion webhook (epic #182) — auto re-test loop.
    # Gated at runtime by APP_INBOUND_HANDBACK_ENABLED; auth via shared secret.
    from .routes import handback as handback_routes

    app.include_router(
        handback_routes.router,
        prefix="/api/handback",
        tags=["Handback"],
    )
    # Public test-acceptance badge SVGs (#241) — embeddable in README/Backstage.
    from .routes import badges as badge_routes

    app.include_router(
        badge_routes.router,
        prefix="/api/badges",
        tags=["Badges"],
    )

    # Copilot cloud agent MCP endpoint (epic #277 C3) — mounted at /mcp so
    # it matches the URL registered in repo Settings → Copilot → MCP servers.
    app.include_router(mcp_copilot_routes.router)
    app.include_router(
        settings_routes.router, prefix="/api/settings", tags=["Settings"]
    )
    # Claude-profile settings endpoints — extracted from settings.py (#360);
    # same /api/settings prefix.
    app.include_router(
        settings_claude_profiles_routes.router,
        prefix="/api/settings",
        tags=["Settings"],
    )
    # API-profile settings endpoints — extracted from settings.py (#360).
    app.include_router(
        settings_api_profiles_routes.router,
        prefix="/api/settings",
        tags=["Settings"],
    )
    # Local-LLM / Ollama / OpenAI-compat settings endpoints — #360.
    app.include_router(
        settings_llm_providers_routes.router,
        prefix="/api/settings",
        tags=["Settings"],
    )
    app.include_router(
        cli_accounts_routes.router, prefix="/api/settings", tags=["CLI Accounts"]
    )
    app.include_router(llm_endpoints_routes.router)
    app.include_router(files.router, prefix="/api/files", tags=["Files"])
    app.include_router(terminal.router, prefix="/api/terminals", tags=["Terminals"])

    # Email OAuth + account management routes (prefix defined in router: /api/email)
    app.include_router(email.router)

    # GitHub routes
    app.include_router(github.router, prefix="/api/github", tags=["GitHub"])
    # GitHub CLI/auth/token endpoints — extracted from github.py (#360); same prefix.
    app.include_router(github_auth.router, prefix="/api/github", tags=["GitHub"])

    # Capability discovery (Epic #44 R2) — always mounted; the frontend
    # consults this on load to know whether to render the Live Agent
    # Console tab.  The router already declares its own prefix.
    app.include_router(capabilities.router, tags=["Capabilities"])
    app.include_router(search.router, tags=["Search"])
    app.include_router(mcp.router)

    # Remote HTTP+SSE MCP server (Epic #50 / Issue #83) — opt-in via
    # TFACTORY_MCP_REMOTE_ENABLED=true.  Exposes the TFactory task
    # control plane to non-Claude MCP clients (Cursor, Continue.dev,
    # custom scripts).
    from . import mcp_remote

    if mcp_remote.is_enabled():
        from .mcp_remote.server import router as mcp_remote_router

        app.include_router(mcp_remote_router)
        logger.info("Remote MCP server enabled — mounted at /api/mcp-remote")

    # Stdio MCP control-plane proxy (Issue #154).
    # acw_-keyed proxy in front of the operations the stdio MCP exercises,
    # so enterprise installs can hand each laptop a scoped key instead of
    # the host-wide admin token. Legacy admin token still works as a wildcard
    # so v1.0 single-user deployments are unaffected — always mounted.
    from .mcp_stdio import router as mcp_stdio_router

    app.include_router(mcp_stdio_router)
    logger.info("Stdio MCP proxy mounted at /api/mcp-stdio")

    # Auto-Fix routes (multi-provider polling backing useAutoFix.ts).
    # Endpoints live under /api/projects/{id}/auto-fix/* so they match
    # the per-project nesting the frontend already follows.
    app.include_router(auto_fix.router, prefix="/api/projects", tags=["Auto-Fix"])

    # Git and utility routes
    app.include_router(git.router, prefix="/api/git", tags=["Git"])
    app.include_router(git.ollama_router, prefix="/api/ollama", tags=["Ollama"])
    app.include_router(
        git.claude_code_router, prefix="/api/claude-code", tags=["Claude Code"]
    )
    app.include_router(git.mcp_router, prefix="/api/mcp", tags=["MCP"])
    # Source-update endpoints — extracted from git.py into git_updates (#360).
    app.include_router(git_updates.router, prefix="/api/updates", tags=["Updates"])

    # Memory infrastructure routes
    app.include_router(context.router, prefix="/api/memory", tags=["Memory"])

    # Logs viewing routes
    app.include_router(logs_routes.router, prefix="/api/logs", tags=["Logs"])

    # Skills knowledge base routes
    app.include_router(skills.router, prefix="/api/skills", tags=["Skills"])

    # Include WebSocket routers
    app.include_router(logs_ws.router, tags=["WebSocket"])
    app.include_router(progress_ws.router, tags=["WebSocket"])
    app.include_router(terminal_ws.router, tags=["WebSocket"])
    app.include_router(events_ws.router, tags=["WebSocket"])

    # Epic #44 R1 — rmux Live Agent Console (opt-in).  Only mount when
    # TFACTORY_RMUX_ENABLED=true; otherwise the agent-console routes
    # are 404 and the JS frontend hides the Live Console tab.  Bank
    # pilot image (WITH_RMUX=false) cannot reach this code anyway —
    # the rmux/ package imports break at module load when the
    # bundled binary isn't present.
    from .rmux import is_rmux_enabled

    if is_rmux_enabled():
        from .rmux import console_router

        app.include_router(console_router)
        logger.info("[main] rmux Live Agent Console enabled — bridge router mounted")

    # Epic #26 P6 (wired in v3.0.2) — Prometheus /metrics. Called
    # AFTER all routers are mounted so the instrumentator can derive
    # cardinality-capped `handler` labels from FastAPI's route table.
    # Optional METRICS_SCRAPE_TOKEN bearer gate is read from env at
    # install time.
    from .observability import install_metrics

    install_metrics(app)

    # Factory#516 — OTLP distributed tracing. Also after the routers, so
    # FastAPI instrumentation sees the full route table. A no-op unless
    # OTEL_EXPORTER_OTLP_ENDPOINT is set, which it is only in-cluster, so
    # tests and local runs pay nothing. When it IS set, init_tracing()
    # proves the endpoint and credential with one empty export before it
    # claims to be enabled — see observability/tracing.py.
    # Deferred like install_metrics above, and for the same reason:
    # create_app() is the only caller and the module pulls the OTel SDK,
    # which must not be an import-time cost of `import server.main`.
    from .observability import init_tracing  # noqa: PLC0415

    init_tracing(app)

    # Health check endpoint (no auth required)
    @app.get("/api/health")
    async def health_check():
        from .provider_health import provider_credential_health

        return {
            "status": "healthy",
            "version": app.version,
            # Provider-credential config pre-flight (#109) — booleans only, no
            # secrets; CFactory surfaces it as a provider-auth health tile.
            "provider_auth": provider_credential_health(),
        }

    # Mount static files for SPA (if build directory exists). See the
    # module-level SPAStaticFiles for cache policy and the non-HTTP-scope
    # guard (#670).
    static_dir = Path(__file__).parent.parent / "static"
    if static_dir.exists():
        app.mount(
            "/", SPAStaticFiles(directory=str(static_dir), html=True), name="static"
        )
    else:
        # Placeholder for development
        @app.get("/")
        async def root():
            return {
                "message": "TFactory Web Server",
                "docs": "/docs",
                "note": "Frontend not built yet. Run 'npm run build' in apps/frontend-web/",
            }

    return app


# Create the app instance
app = create_app()


# Add Bearer token auth to OpenAPI schema so Swagger UI shows the Authorize button
def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    openapi_schema.setdefault("components", {})["securitySchemes"] = {
        "BearerAuth": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT",
            "description": "JWT access token or legacy API token",
        }
    }
    openapi_schema["security"] = [{"BearerAuth": []}]
    app.openapi_schema = openapi_schema
    return openapi_schema


app.openapi = custom_openapi


if __name__ == "__main__":
    import uvicorn

    settings = get_settings()

    # AIFactory#1290: never come up with a KMS backend that was selected but
    # cannot be constructed - every credential read/write would fail later.
    enforce_kms_safety()

    # Build uvicorn config
    uvicorn_config = {
        "app": "server.main:app",
        "host": settings.HOST,
        "port": settings.PORT,
        "reload": settings.DEBUG,
    }

    # Add SSL if enabled
    if settings.SSL_ENABLED:
        uvicorn_config["ssl_certfile"] = settings.SSL_CERTFILE
        uvicorn_config["ssl_keyfile"] = settings.SSL_KEYFILE
        logger.info(f"HTTPS enabled with certificate: {settings.SSL_CERTFILE}")

    uvicorn.run(**uvicorn_config)

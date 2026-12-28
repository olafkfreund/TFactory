"""
Configuration settings for TFactory Web Server.

Settings are loaded from environment variables with sensible defaults.
"""

import json
import os
import secrets
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode

from .paths import get_data_dir, get_data_file, write_secret_file


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Server configuration
    HOST: str = "0.0.0.0"
    PORT: int = 3103
    DEBUG: bool = False

    # SSL configuration
    SSL_ENABLED: bool = False
    SSL_CERTFILE: str = ""  # Path to SSL certificate
    SSL_KEYFILE: str = ""  # Path to SSL private key

    # Authentication
    API_TOKEN: str = Field(default="", repr=False)  # Will generate default if not set
    LEGACY_SHARED_TOKEN_FULL_ACCESS: bool = True

    # Federated search (#149). The cockpit (CFactory) aggregates every portal's
    # work and exposes a ranked /api/search; this portal proxies to it so its ⌘K
    # palette offers the same cross-portal search same-origin. CFACTORY_SEARCH_URL
    # is the cockpit's in-cluster base; CFACTORY_READ_KEY is a read-scoped cockpit
    # key. Both empty = feature off (proxy returns an empty result set).
    CFACTORY_SEARCH_URL: str = "http://cfactory.factory.svc.cluster.local:3111"
    CFACTORY_READ_KEY: str = ""
    DISABLE_AUTH: bool = False  # Set to True to disable auth (dev only)
    # Escape hatch for DISABLE_AUTH on a non-loopback HOST. Off by default so
    # the startup guard hard-fails an unauthenticated network binding.
    ALLOW_INSECURE_AUTH: bool = False

    # JWT Configuration
    JWT_SECRET: str = Field(default="", repr=False)  # Auto-generated if not set
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    JWT_ALGORITHM: str = "HS256"

    # Database
    DATABASE_URL: str = ""  # Auto-generated if not set (sqlite+aiosqlite:///...)
    # Alembic migration behaviour at app boot. P1.4 of Epic #26.
    #   true  → app boot runs `alembic upgrade head` (default; suits local
    #           dev + simple deployments)
    #   false → app boot only verifies the schema is at head and fails fast
    #           if not. Use this in K8s deployments where a Helm Job runs
    #           migrations out-of-band before the app pods start (allows
    #           the app role to lack DDL privileges).
    MIGRATIONS_AUTO_APPLY: bool = True

    # Paths
    PROJECTS_DATA_DIR: str = ""  # Directory to store project metadata
    BACKEND_PATH: str = ""  # Path to apps/backend

    # WS3 tenant hygiene: project persistence backend. "json" = legacy
    # projects.json (default, unchanged); "db" = org-scoped DB rows. The route
    # cutover to the store is a later slice; this flag selects the backend.
    PROJECTS_BACKEND: str = "json"

    # CORS — localhost defaults. Override or extend via APP_CORS_ORIGINS env var.
    # Accepts a comma-separated string ("https://a.com,https://b.com") or a JSON list.
    CORS_ORIGINS: Annotated[list[str], NoDecode] = [
        "http://localhost:3100",
        "http://localhost:3000",
        "https://localhost:3100",
        "https://localhost:3000",
        "https://localhost:3103",
    ]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v):
        if isinstance(v, str):
            stripped = v.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [s.strip() for s in stripped.split(",") if s.strip()]
        return v

    # Terminal
    DEFAULT_SHELL: str = "/bin/bash"
    MAX_TERMINALS: int = 20

    # Task execution
    MAX_CONCURRENT_TASKS: int = 5

    # Liveness watchdog (#95) — periodic sweep that flags a silent in-flight
    # stage as `stalled`. OFF by default; opt in with APP_LIVENESS_SWEEP_ENABLED.
    LIVENESS_SWEEP_ENABLED: bool = False
    LIVENESS_SWEEP_INTERVAL_SECONDS: int = 300  # how often to sweep
    LIVENESS_SWEEP_DEADLINE_SECONDS: float = 600  # idle budget before stalled

    # Inline-orphan startup reconcile (#774) — one-shot at boot: fail any spec
    # stranded at `planning`/`generating` by a control-plane roll (those inline
    # stages have no Job for the #767 reaper to see). Safe under the RWO
    # workspaces PVC (a fresh pod only mounts after the dead one released it).
    # ON by default; set APP_INLINE_ORPHAN_RECONCILE_ENABLED=0 to disable (e.g.
    # a dev server started with --reload, where subprocesses outlive the reload).
    INLINE_ORPHAN_RECONCILE_ENABLED: bool = True

    # Multi-replica safety (#1599): each process heartbeats under the workspaces
    # volume; a peer only reaps an inline stage whose owner stopped beating. On
    # SIGTERM the pod waits up to SHUTDOWN_DRAIN_SECONDS for its own inline
    # stages (keep it below the pod's terminationGracePeriodSeconds).
    INSTANCE_HEARTBEAT_SECONDS: float = 15
    SHUTDOWN_DRAIN_SECONDS: float = 600

    # Auto-Fix (#1948) — most new issues one poll starts, oldest first; the rest
    # wait for a later poll. Every start is a paid run. 0 starts none.
    AUTO_FIX_MAX_STARTS_PER_ROUND: int = Field(3, ge=0)

    # Minutes between the server's own checks on delegated tasks (#1979); 0 = off.
    DELEGATION_FOLLOW_INTERVAL_MINUTES: int = Field(5, ge=0)

    # Worktree GC (#742) — one-shot at boot: remove the per-spec git worktree of
    # terminal specs to reclaim disk on the workspaces PVC (#781). ON by default;
    # set APP_WORKTREE_GC_ENABLED=0 to disable.
    WORKTREE_GC_ENABLED: bool = True

    # Completion-event outbox relay (#281) — drains the durable outbox so
    # RFC-0001 completion events reach CFactory at-least-once, surviving crashes
    # and transient sink outages. OFF by default; opt in with
    # APP_COMPLETION_RELAY_ENABLED (the Triager enqueues only when
    # TFACTORY_COMPLETION_OUTBOX is also set).
    COMPLETION_RELAY_ENABLED: bool = False
    COMPLETION_RELAY_INTERVAL_SECONDS: int = 30  # how often to drain the outbox

    # Inbound AIFactory completion webhook (epic #182) — closes the automatic
    # fail→handback→fix→re-test loop. AIFactory POSTs to
    # /api/handback/aifactory-complete when its QA Fixer finishes; we re-fire
    # the pipeline (bounded by TFACTORY_HANDBACK_MAX_CYCLES). OFF by default;
    # the endpoint validates a shared secret in the X-TFactory-Handback-Token
    # header against INBOUND_HANDBACK_SECRET.
    INBOUND_HANDBACK_ENABLED: bool = False
    INBOUND_HANDBACK_SECRET: str = Field(default="", repr=False)

    # Task-route RBAC (#1450) — per-org role check (`member`) on the task
    # write routes. OFF by default = shadow mode: the decision is computed and a
    # would-deny is logged + audited, but the response is never changed. Flip on
    # (APP_RBAC_ENFORCE_TASK_ROUTES=1) once the shadow log shows no false denies.
    RBAC_ENFORCE_TASK_ROUTES: bool = False

    class Config:
        env_file = ".env"
        env_prefix = "APP_"
        # Ignore unknown keys in .env / the environment. The shared .env also
        # carries backend-only vars (e.g. TFACTORY_COMPLETION_WEBHOOK) that the
        # agents read directly via os.environ; without this, pydantic-settings
        # raises `extra_forbidden` and the whole web-server fails to start.
        extra = "ignore"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        # Generate default token if not set
        if not self.API_TOKEN:
            self.API_TOKEN = self._get_or_generate_token()

        # Generate JWT secret if not set
        if not self.JWT_SECRET:
            self.JWT_SECRET = self._get_or_generate_jwt_secret()

        # Set default paths
        if not self.BACKEND_PATH:
            # Assume we're in apps/web-server, backend is at ../backend
            self.BACKEND_PATH = str(Path(__file__).parent.parent.parent / "backend")

        if not self.PROJECTS_DATA_DIR:
            self.PROJECTS_DATA_DIR = str(get_data_dir())

        # Set default database URL
        if not self.DATABASE_URL:
            self.DATABASE_URL = f"sqlite+aiosqlite:///{self.PROJECTS_DATA_DIR}/data.db"

        # Set up SSL paths if enabled
        if self.SSL_ENABLED:
            self._setup_ssl()

    def _get_or_generate_token(self) -> str:
        """Get existing token or generate a new one."""
        token_file = get_data_file(".token")

        if token_file.exists():
            return token_file.read_text().strip()

        # Generate new token
        token = secrets.token_urlsafe(32)

        # Save token
        write_secret_file(token_file, token)  # 0600 from creation, no readable window

        # #324 (M1): never print the token value — stdout lands in container /
        # CI / journald logs. Point operators at the 0600 file instead.
        print(f"\n{'=' * 60}")
        print("TFactory - First Run Setup")
        print(f"{'=' * 60}")
        print(f"Generated API token saved to: {token_file}")
        print(f"Read it with:  cat {token_file}")
        print("\nThen authenticate API requests with:")
        print("  Authorization: Bearer <token>")
        print(f"{'=' * 60}\n")

        return token

    def _get_or_generate_jwt_secret(self) -> str:
        """Get existing JWT secret or generate a new one.

        The secret is persisted to ~/.tfactory/.jwt_secret so it
        survives server restarts, keeping existing tokens valid.
        """
        secret_file = get_data_file(".jwt_secret")

        if secret_file.exists():
            return secret_file.read_text().strip()

        # Generate new secret
        secret = secrets.token_urlsafe(32)

        # Save secret
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        write_secret_file(secret_file, secret)  # 0600 from creation, no readable window

        return secret

    def assert_safe_auth_binding(self) -> None:
        """Refuse to boot unauthenticated on a non-loopback host.

        ``DISABLE_AUTH=true`` injects a default admin into every request
        (dev-only convenience). Combined with a non-loopback ``HOST`` (the
        default is ``0.0.0.0``) this exposes an unauthenticated control
        plane to the network. Hard-fail unless the operator has explicitly
        opted in via ``APP_ALLOW_INSECURE_AUTH=true``.
        """
        if not self.DISABLE_AUTH:
            return

        loopback_hosts = {"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"}
        host = (self.HOST or "").strip().lower()
        if host in loopback_hosts:
            return

        if self.ALLOW_INSECURE_AUTH:
            return

        # The pytest suite boots the real app with DISABLE_AUTH on 0.0.0.0 inside
        # an isolated runner; exempt a live test run so the guard does not break
        # CI. PYTEST_CURRENT_TEST is set only while pytest runs, never in a real
        # deployment, so the guard still protects production.
        if "PYTEST_CURRENT_TEST" in os.environ:
            return

        raise RuntimeError(
            "Refusing to start: DISABLE_AUTH is true while HOST="
            f"{self.HOST!r} is not loopback. This exposes an "
            "unauthenticated admin control plane to the network. "
            "Bind HOST to 127.0.0.1/::1 for local dev, or set "
            "APP_ALLOW_INSECURE_AUTH=true to override (NOT recommended)."
        )

    def _setup_ssl(self) -> None:
        """Set up SSL certificates, generating self-signed if needed."""
        import subprocess

        ssl_dir = get_data_dir() / "ssl"
        ssl_dir.mkdir(parents=True, exist_ok=True)

        cert_file = ssl_dir / "cert.pem"
        key_file = ssl_dir / "key.pem"

        # Use provided paths or defaults
        if self.SSL_CERTFILE and self.SSL_KEYFILE:
            # User provided custom paths
            if not Path(self.SSL_CERTFILE).exists():
                raise ValueError(f"SSL certificate not found: {self.SSL_CERTFILE}")
            if not Path(self.SSL_KEYFILE).exists():
                raise ValueError(f"SSL key not found: {self.SSL_KEYFILE}")
            return

        # Generate self-signed certificate if not exists
        if not cert_file.exists() or not key_file.exists():
            print(f"\n{'=' * 60}")
            print("TFactory - SSL Setup")
            print(f"{'=' * 60}")
            print("Generating self-signed SSL certificate...")

            try:
                subprocess.run(
                    [
                        "openssl",
                        "req",
                        "-x509",
                        "-newkey",
                        "rsa:4096",
                        "-keyout",
                        str(key_file),
                        "-out",
                        str(cert_file),
                        "-days",
                        "365",
                        "-nodes",
                        "-subj",
                        "/CN=localhost/O=TFactory/C=US",
                    ],
                    check=True,
                    capture_output=True,
                )
                key_file.chmod(0o600)
                print(f"Certificate generated: {cert_file}")
                print(f"Private key generated: {key_file}")
                print("\nNOTE: This is a self-signed certificate.")
                print("Your browser will show a security warning.")
                print(f"{'=' * 60}\n")
            except subprocess.CalledProcessError as e:
                raise RuntimeError(
                    f"Failed to generate SSL certificate: {e.stderr.decode()}"
                )
            except FileNotFoundError:
                raise RuntimeError(
                    "OpenSSL not found. Install OpenSSL to enable HTTPS."
                )

        # Set paths to generated certificates
        self.SSL_CERTFILE = str(cert_file)
        self.SSL_KEYFILE = str(key_file)


# Global settings instance
settings = Settings()


def get_settings() -> Settings:
    """Get the settings instance."""
    return settings

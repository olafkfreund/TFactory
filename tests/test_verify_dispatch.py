#!/usr/bin/env python3
"""Tests for the env-gated verify control/execution split (RFC-0016, TFactory #466).

Covers:
- ``verify_exec_mode`` selects in-pod (default / any other value) vs kubejob
  (``TFACTORY_VERIFY_EXEC=kubejob``).
- ``build_verify_job_manifest`` produces a correct Job: the configured image, the
  ``python -m agents.verify_pipeline`` command (plain, or wrapped in ``nix
  develop`` when ``nix_develop`` is set), the worktree + warm-store mounts, the
  ``tfactory-sandbox`` SA with token automount (it dispatches nested lane Jobs),
  and the JOB_ID / CORRELATION_KEY / FACTORY_SERVICE / PYTHONPATH env.
- ``resolve_verify_image`` prefers TFACTORY_VERIFY_IMAGE, then TFACTORY_IMAGE,
  then the thin nix-runner fallback (the #466 "use the service's own image" fix
  so the orchestration Job can import the ``agents`` backend).
- ``verify_job_name`` is DNS-1123 safe and prefixed ``factory-tfactory-``.
- ``dispatch_verify_job`` returns None (fall back to in-pod) when the sandbox is
  unconfigured, and records a queued row + k8s-job worker_ref when it is; the
  applied Job runs on the verify (runtime) image, plain ``python -m
  agents.verify_pipeline`` (no outer nix develop — the lanes it spawns do that),
  with the backend on PYTHONPATH.
- ``reconcile_verify_job`` / ``is_terminal_record`` mark terminal from the
  durable row (the control plane reconciles by polling Postgres).
- ``reap_if_orphaned`` marks a vanished or deadline-exceeded Job ``stuck`` (#464)
  and leaves an already-terminal / still-running row untouched.

The durable store is the REAL ``DbJobStateStore`` on in-memory async SQLite (no
Postgres / no cluster), injected via the ``store=`` seam.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest
import pytest_asyncio
from agents import completion_outbox as ob
from agents import gen_functional as gf
from agents import verify_dispatch as vd
from agents import verify_workspace as vw
from agents.verify_dispatch import (
    VerifyJobConfig,
    build_verify_job_manifest,
    is_terminal_record,
    resolve_backend_path,
    resolve_verify_image,
    verify_exec_mode,
    verify_job_name,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from tools.runners import job_dispatch
from tools.runners.job_dispatch import assert_job_policy

from tests.test_verify_workspace import (
    fake_s3,  # noqa: F401 - reuse the in-memory S3 fixture
)

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from server.database.models import Base  # noqa: E402
from server.services.job_state_store import (  # noqa: E402
    DbJobStateStore,
    get_job_state_store,
)

_IMAGE = "ghcr.io/olafkfreund/tfactory-runner-nix:latest"
# The TFactory RUNTIME image (ships the `agents` backend) the verify Job uses.
_RUNTIME_IMAGE = "ghcr.io/olafkfreund/tfactory:latest"
_BACKEND_PATH = "/home/projects/MagesticAI/apps/backend"
_WEB_SERVER_PATH = "/home/projects/MagesticAI/apps/web-server"


@pytest_asyncio.fixture
async def store():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield get_job_state_store(s)
    await engine.dispose()


@pytest.fixture(autouse=True)
def _fake_workspace_pack(monkeypatch, tmp_path):
    monkeypatch.setattr(vd, "_control_plane_data_root", lambda: str(tmp_path))
    pack = vd._pack_workspace_for
    monkeypatch.setattr(
        vd,
        "_pack_workspace_for",
        lambda **_kw: "s3://factory-artifacts/test/workspace.tar.gz",
    )
    return pack


@pytest.fixture
def spec_dir(tmp_path):
    spec = tmp_path / "spec"
    spec.mkdir()
    return spec


class _FakeSandbox:
    """Stand-in for ``KubeJobSandbox`` — carries the coordinates dispatch reads."""

    def __init__(self, namespace="factory", data_root="/home/nonroot/.tfactory"):
        self.namespace = namespace
        self.data_root = data_root
        self.image = _IMAGE
        self.nix_store_pvc = "tfactory-nix-store"


class _RecordingApply:
    """Injectable ``apply_fn`` that records the manifest it was asked to create."""

    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail

    async def __call__(self, namespace: str, manifest: dict) -> None:
        self.calls.append((namespace, manifest))
        if self.fail:
            raise RuntimeError("simulated k8s apply failure")


# ─── verify_exec_mode (env selects in-pod vs kubejob) ─────────────────────────


def test_verify_exec_mode_defaults_inpod(monkeypatch):
    monkeypatch.delenv("TFACTORY_VERIFY_EXEC", raising=False)
    assert verify_exec_mode() == "inpod"


def test_verify_exec_mode_kubejob_opt_in(monkeypatch):
    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "kubejob")
    assert verify_exec_mode() == "kubejob"


def test_verify_exec_mode_unknown_value_is_inpod(monkeypatch):
    # Any value other than the exact "kubejob" keeps the safe default.
    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "docker")
    assert verify_exec_mode() == "inpod"


# ─── resolve_verify_image / resolve_backend_path (#466 "service's own image") ──


def test_resolve_verify_image_prefers_explicit_override(monkeypatch):
    monkeypatch.setenv("TFACTORY_VERIFY_IMAGE", _RUNTIME_IMAGE)
    monkeypatch.setenv("TFACTORY_IMAGE", "ghcr.io/x/other:1")
    # The explicit verify-image override wins, even over the running image.
    assert resolve_verify_image(_IMAGE) == _RUNTIME_IMAGE


def test_resolve_verify_image_uses_running_image_when_no_override(monkeypatch):
    monkeypatch.delenv("TFACTORY_VERIFY_IMAGE", raising=False)
    monkeypatch.setenv("TFACTORY_IMAGE", _RUNTIME_IMAGE)
    # The chart-injected running image is the default verify image (ships agents).
    assert resolve_verify_image(_IMAGE) == _RUNTIME_IMAGE


def test_resolve_verify_image_falls_back_to_nix_runner_when_unset(monkeypatch):
    monkeypatch.delenv("TFACTORY_VERIFY_IMAGE", raising=False)
    monkeypatch.delenv("TFACTORY_IMAGE", raising=False)
    # Last resort (dev/test): the thin nix runner — logged WARNING, still buildable.
    assert resolve_verify_image(_IMAGE) == _IMAGE


def test_resolve_backend_path_default_and_override(monkeypatch):
    monkeypatch.delenv("APP_BACKEND_PATH", raising=False)
    assert resolve_backend_path() == _BACKEND_PATH
    monkeypatch.setenv("APP_BACKEND_PATH", "/opt/tf/backend")
    assert resolve_backend_path() == "/opt/tf/backend"


# ─── verify_job_name (DNS-1123 safe, prefixed) ────────────────────────────────


def test_verify_job_name_prefix_and_dns_safe():
    name = verify_job_name("proj-abc:042-verify")
    assert name.startswith("factory-tfactory-")
    assert len(name) <= 63
    assert re.fullmatch(r"[a-z0-9-]+", name) is not None


def test_verify_job_name_sanitizes_and_truncates():
    name = verify_job_name("A_VERY/LONG::Job__Id::With::Junk::1234567890")
    assert name.startswith("factory-tfactory-")
    assert len(name) <= 63
    assert re.fullmatch(r"[a-z0-9-]+", name) is not None


# ─── build_verify_job_manifest (Job manifest correctness) ─────────────────────


def _cfg(**kw) -> VerifyJobConfig:
    base = {
        "job_id": "proj-abc:042-verify",
        # The verify Job runs on the RUNTIME image (ships `agents`), not the thin
        # nix runner — that was the #466 ModuleNotFoundError bug.
        "image": _RUNTIME_IMAGE,
        "spec_subpath": "workspaces/proj/.tfactory/specs/042",
        "project_subpath": "workspaces/proj",
        "workspace_uri": "s3://factory-artifacts/tfactory/test/workspace.tar.gz",
        "nix_store_pvc": "tfactory-nix-store",
        "correlation_key": 482,
        "backend_path": _BACKEND_PATH,
    }
    base.update(kw)
    return VerifyJobConfig(**base)  # type: ignore[arg-type]


def test_seed_creds_off_by_default(monkeypatch):
    # No TFACTORY_VERIFY_CLI_CREDS_SECRET → env-auth-only path (#480) unchanged:
    # no seed initContainer, no cc-* / cli-creds volumes.
    monkeypatch.delenv("TFACTORY_VERIFY_CLI_CREDS_SECRET", raising=False)
    pod = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    # The base manifest has a seed-nix-store initContainer; we must NOT add a
    # seed-creds one (nor any cli-creds / cc-* volumes) when off.
    init_names = {c["name"] for c in pod.get("initContainers", [])}
    assert "seed-creds" not in init_names
    vol_names = {v["name"] for v in pod.get("volumes", [])}
    assert "cli-creds" not in vol_names
    assert "cc-claude" not in vol_names


def test_seed_creds_injected_when_secret_configured(monkeypatch):
    # #481: opt-in file-auth credential seeding into the verify Job pod.
    monkeypatch.setenv("TFACTORY_VERIFY_CLI_CREDS_SECRET", "factory-cli-creds")
    pod = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]

    init = next(c for c in pod["initContainers"] if c["name"] == "seed-creds")
    assert init["image"].startswith("busybox")
    seed_mount = next(mt for mt in init["volumeMounts"] if mt["name"] == "cli-creds")
    assert seed_mount["mountPath"] == "/seed"
    assert seed_mount.get("readOnly") is True
    script = init["args"][0]
    for key in (
        "claude-credentials.json",
        "codex-auth.json",
        "copilot-apps.json",
        "gemini-oauth_creds.json",
    ):
        assert f"/seed/{key}" in script
    assert "|| true" in script  # tolerant: a missing provider file never aborts

    cli = next(v for v in pod["volumes"] if v["name"] == "cli-creds")
    assert cli["secret"]["secretName"] == "factory-cli-creds"

    mounts = {mt["mountPath"] for mt in pod["containers"][0]["volumeMounts"]}
    assert {
        "/home/nonroot/.claude",
        "/home/nonroot/.codex",
        "/home/nonroot/.gemini",
        "/home/nonroot/.config",
    } <= mounts


def test_seed_creds_init_container_is_hardened(monkeypatch):
    # #651: the seed-creds initContainer carries the same hardened
    # securityContext as the lane/seed containers (no escalation, drop ALL +
    # required capability add-backs).
    monkeypatch.setenv("TFACTORY_VERIFY_CLI_CREDS_SECRET", "factory-cli-creds")
    pod = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    init = next(c for c in pod["initContainers"] if c["name"] == "seed-creds")
    sc = init["securityContext"]
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"]


def test_verify_job_pod_pins_seccomp_runtime_default():
    # #651: the verify-orchestration Job inherits the shared builder's pod
    # hardening (seccomp RuntimeDefault) and its container the restricted
    # securityContext.
    pod = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    sc = pod["containers"][0]["securityContext"]
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["capabilities"]["drop"] == ["ALL"]


def test_manifest_is_a_job_with_the_configured_image():
    m = build_verify_job_manifest(_cfg())
    assert m["kind"] == "Job"
    assert m["spec"]["backoffLimit"] == 0  # no silent retries
    c = m["spec"]["template"]["spec"]["containers"][0]
    assert c["image"] == _RUNTIME_IMAGE


def test_manifest_runs_verify_pipeline_directly_by_default():
    # Default (nix_develop=False) — the orchestration Job runs the pipeline plainly
    # on the runtime image; the lanes it spawns nix-develop, not this Job (#466).
    m = build_verify_job_manifest(_cfg(nix_develop=False))
    cmd = m["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert "nix develop" not in cmd
    assert "python -m agents.verify_pipeline" in cmd
    assert "--spec /work/workspaces/proj/.tfactory/specs/042" in cmd
    assert "--project /work/workspaces/proj" in cmd
    assert "--job-id proj-abc:042-verify" in cmd
    assert "--correlation-key 482" in cmd


def test_manifest_can_still_wrap_in_nix_develop():
    # The builder retains the nix-develop capability for callers that want the
    # toolchain from a per-task flake; it targets the PROJECT worktree.
    m = build_verify_job_manifest(_cfg(nix_develop=True))
    cmd = m["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert "nix develop path:/work/workspaces/proj#default" in cmd
    assert "python -m agents.verify_pipeline" in cmd


def test_manifest_nix_develop_targets_explicit_flake_subpath():
    # When the flake lives in a different dir than the project, develop that dir.
    m = build_verify_job_manifest(_cfg(flake_subpath="workspaces/proj/env"))
    cmd = m["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert "nix develop path:/work/workspaces/proj/env#default" in cmd


def test_manifest_without_nix_develop_runs_verify_directly():
    # A non-nix task (no flake) must run the verify directly on the image, not
    # nix develop a nonexistent flake.
    m = build_verify_job_manifest(_cfg(nix_develop=False))
    cmd = m["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert "nix develop" not in cmd
    assert "python -m agents.verify_pipeline" in cmd


def test_manifest_propagates_nix_sandbox_env_when_set(monkeypatch):
    # The verify pipeline running inside the Job dispatches the nested Nix lane
    # Job via nix_runner_from_env(), which reads these off the env. They live on
    # the Deployment but aren't inherited by the dispatched Job, so the manifest
    # must forward them — else the Nix lane silently falls back to host.
    monkeypatch.setenv(
        "TFACTORY_NIX_RUNNER_IMAGE", "ghcr.io/x/tfactory-runner-nix:latest"
    )
    monkeypatch.setenv("TFACTORY_WORKSPACES_PVC", "tfactory-data")
    monkeypatch.setenv("TFACTORY_NIX_STORE_PVC", "tfactory-nix-store")
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in ps["containers"][0]["env"]}
    assert env["TFACTORY_NIX_RUNNER_IMAGE"] == "ghcr.io/x/tfactory-runner-nix:latest"
    assert "TFACTORY_WORKSPACES_PVC" not in env
    assert env["TFACTORY_NIX_STORE_PVC"] == "tfactory-nix-store"


def test_nix_github_secret_reaches_the_dispatched_job(monkeypatch):
    """#1617: the nested lane Job is dispatched from inside this one."""
    monkeypatch.setenv("TFACTORY_NIX_GITHUB_SECRET", "gh-nix")
    monkeypatch.setenv("TFACTORY_NIX_GITHUB_SECRET_KEY", "pat")
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in ps["containers"][0]["env"]}
    assert env["TFACTORY_NIX_GITHUB_SECRET"] == "gh-nix"
    assert env["TFACTORY_NIX_GITHUB_SECRET_KEY"] == "pat"


def test_nix_in_image_flag_reaches_the_dispatched_job(monkeypatch):
    """#623: the flag MUST travel with TFACTORY_NIX_STORE_PVC.

    nix_runner_from_env() runs again *inside* the dispatched Job. If the flag
    does not reach it, it reads False there and re-mounts the very RWO PVC the
    flag exists to drop — the flip lands on the control plane and silently misses
    the nested Job. That half-applied shape is exactly how AIFactory#840 broke
    its gate lane.
    """
    monkeypatch.setenv(
        "TFACTORY_NIX_RUNNER_IMAGE", "ghcr.io/x/tfactory-runner-nix:latest"
    )
    monkeypatch.setenv("TFACTORY_NIX_STORE_PVC", "tfactory-nix-store")
    monkeypatch.setenv("TFACTORY_NIX_IN_IMAGE", "true")
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in ps["containers"][0]["env"]}
    assert env.get("TFACTORY_NIX_IN_IMAGE") == "true", env


def test_bash_sandbox_flag_reaches_the_dispatched_job(monkeypatch):
    """#1012: the agent's bwrap sandbox defaults ON inside the Job.

    core.client enables the OS-level bash sandbox unless AIFACTORY_BASH_SANDBOX
    says otherwise. The control-plane Deployment sets it false (k3d), but the
    dispatched Job builds a curated env, so without forwarding it the agent
    re-enables bwrap inside a pod whose own seccompProfile (RuntimeDefault,
    kube_sandbox #651) forbids unshare(CLONE_NEWUSER). Every agent Bash call
    then fails and no test process starts, while the run still reaches
    ``triaged`` with all five lanes ``pending`` — a verify that verified
    nothing and does not look like a failure.
    """
    monkeypatch.setenv("AIFACTORY_BASH_SANDBOX", "false")
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in ps["containers"][0]["env"]}
    assert env.get("AIFACTORY_BASH_SANDBOX") == "false", env


def test_bash_sandbox_flag_is_not_invented_when_unset(monkeypatch):
    """Forward the operator's choice; never manufacture one.

    On a cluster that can run bwrap the flag is unset and the sandbox should
    stay on. Emitting a default here would silently disable the agent sandbox
    everywhere the verify Job runs, which is the opposite failure and a worse
    one.
    """
    monkeypatch.delenv("AIFACTORY_BASH_SANDBOX", raising=False)
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in ps["containers"][0]["env"]}
    assert "AIFACTORY_BASH_SANDBOX" not in env, env


def test_manifest_omits_nix_sandbox_env_when_unset(monkeypatch):
    for v in (
        "TFACTORY_NIX_RUNNER_IMAGE",
        "TFACTORY_WORKSPACES_PVC",
        "TFACTORY_NIX_STORE_PVC",
        "TFACTORY_NIX_IN_IMAGE",
        "TFACTORY_SANDBOX_NAMESPACE",
    ):
        monkeypatch.delenv(v, raising=False)
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    names = {e["name"] for e in ps["containers"][0]["env"]}
    assert "TFACTORY_NIX_RUNNER_IMAGE" not in names


def test_triager_side_effect_flags_reach_the_dispatched_job(monkeypatch):
    # #719: the triager runs INSIDE this verify Job; the side-effect flags live
    # only on the control-plane Deployment, so they must be forwarded or the
    # verdict is computed but never posted (git_writer / pr_comment dry-run).
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "1")
    monkeypatch.setenv("TFACTORY_TRIAGER_PR_COMMENT", "1")
    monkeypatch.setenv("TFACTORY_PR_STATUS", "1")
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in ps["containers"][0]["env"]}
    assert env.get("TFACTORY_TRIAGER_GIT_WRITE") == "1", env
    assert env.get("TFACTORY_TRIAGER_PR_COMMENT") == "1", env
    assert env.get("TFACTORY_PR_STATUS") == "1", env


def test_triager_flags_omitted_when_unset(monkeypatch):
    for v in (
        "TFACTORY_TRIAGER_GIT_WRITE",
        "TFACTORY_TRIAGER_PR_COMMENT",
        "TFACTORY_PR_STATUS",
    ):
        monkeypatch.delenv(v, raising=False)
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    names = {e["name"] for e in ps["containers"][0]["env"]}
    assert "TFACTORY_TRIAGER_GIT_WRITE" not in names
    assert "TFACTORY_TRIAGER_PR_COMMENT" not in names


def test_manifest_uses_tfactory_sandbox_sa_with_token_automount():
    # The verify Job dispatches nested per-lane Jobs (Nix pytest/browser lanes via
    # KubeJobSandbox.create_namespaced_job), so it needs the SA token mounted to
    # authenticate to the k8s API — otherwise the nested dispatch fails and the
    # lane silently falls back to the host runner.
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    assert ps["serviceAccountName"] == "tfactory-sandbox"
    assert ps["automountServiceAccountToken"] is True


def test_manifest_mounts_packed_worktree_and_warm_nix_store(monkeypatch):
    monkeypatch.setenv("TFACTORY_WORKSPACES_PVC", "tfactory-data")
    m = build_verify_job_manifest(_cfg())
    ps = m["spec"]["template"]["spec"]
    vols = {v["name"]: v for v in ps["volumes"]}
    assert vols["repo"] == {"name": "repo", "emptyDir": {}}
    assert {
        v["persistentVolumeClaim"]["claimName"]
        for v in vols.values()
        if "persistentVolumeClaim" in v
    } == {"tfactory-nix-store"}
    assert (
        vols["nix-store"]["persistentVolumeClaim"]["claimName"] == "tfactory-nix-store"
    )
    mounts = {vm["name"]: vm for vm in ps["containers"][0]["volumeMounts"]}
    assert mounts["repo"]["mountPath"] == "/work"
    assert mounts["nix-store"]["mountPath"] == "/nix"


def test_manifest_carries_job_state_env():
    c = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env["JOB_ID"] == "proj-abc:042-verify"
    assert env["FACTORY_SERVICE"] == "tfactory"
    assert env["CORRELATION_KEY"] == "482"


def test_manifest_sets_pythonpath_so_agents_imports():
    # The #466 fix: without the backend on PYTHONPATH the verify Job died
    # `ModuleNotFoundError: No module named 'agents'`. Both the backend (agents)
    # and the web-server sibling (server.* for the terminal store write) are set.
    c = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in c["env"]}
    entries = env["PYTHONPATH"].split(":")
    assert _BACKEND_PATH in entries
    assert _WEB_SERVER_PATH in entries
    # The image leaves PYTHONPATH unset, so there must be NO literal k8s self-ref
    # ($(PYTHONPATH)) that k8s would fail to expand and leave as poison text.
    assert "$(PYTHONPATH)" not in env["PYTHONPATH"]


def test_manifest_omits_pythonpath_when_backend_path_blank():
    c = build_verify_job_manifest(_cfg(backend_path=""))["spec"]["template"]["spec"][
        "containers"
    ][0]
    assert all(e["name"] != "PYTHONPATH" for e in c["env"])


def test_manifest_passes_database_url_through_when_set(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://h/db")
    c = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env["DATABASE_URL"] == "postgresql+asyncpg://h/db"


def test_manifest_omits_database_url_when_unset(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    c = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]["containers"][0]
    assert all(e["name"] != "DATABASE_URL" for e in c["env"])


def test_manifest_labels_durable_coordinates():
    manifest = build_verify_job_manifest(_cfg())
    metadata = manifest["metadata"]
    labels = metadata["labels"]
    assert labels["factory.io/kind"] == "verify"
    assert "factory.io/job-id" in labels
    assert metadata["annotations"][job_dispatch.JOB_ID_ANNOTATION] == _cfg().job_id
    assert job_dispatch.JOB_ID_ANNOTATION not in manifest["spec"]["template"].get(
        "metadata", {}
    ).get("annotations", {})


# ─── the shared job-dispatch contract (Factory#483) ───────────────────────────


def test_verify_job_obeys_the_shared_job_policy():
    # This module builds its OWN manifest - it seeds credentials through an
    # initContainer, forwards a 23-var provider allowlist, and needs a service
    # account token, none of which the hub builder models. That is exactly why it
    # used to hand-copy the rules instead of calling them. assert_job_policy is
    # the hub's own checker, vendored byte-exact, so the rules now arrive here by
    # re-vendor rather than by hand-edit.
    assert_job_policy(build_verify_job_manifest(_cfg()))


def test_verify_naming_helpers_come_from_the_vendored_canonical():
    # These were byte-identical hand-copies under a comment naming their source.
    # Behaviour must be unchanged; provenance must not be.
    assert vd.JOB_NAME_PREFIX == job_dispatch.JOB_NAME_PREFIX
    assert vd.TERMINAL_STATES == job_dispatch.TERMINAL_STATES
    assert vd.RECONCILE_BY == job_dispatch.RECONCILE_BY
    assert verify_job_name("proj:042-Go_Hello") == job_dispatch.job_name(
        "tfactory", "proj:042-Go_Hello"
    )
    assert vd._shq("a'b") == job_dispatch._shq("a'b")
    assert vd._short("proj:042-Go_Hello") == job_dispatch._short("proj:042-Go_Hello")


# ─── dispatch_verify_job (fall back vs record) ────────────────────────────────


# ─── #466 env round-4: the verify Job carries the LLM credential (env, not argv) ─
#
# The verify pipeline's evaluator calls create_client → require_auth_token; the
# round-3 Job env lacked the OAuth token, so it died ``ValueError: No OAuth token
# found`` (SAME class as the AIFactory build Job). The fix injects
# CLAUDE_CODE_OAUTH_TOKEN into the container env — secretKeyRef when configured
# (no literal in the manifest), else a resolved value — NEVER argv (cf. #477).


def _clear_oauth_env(monkeypatch):
    for var in (
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_AUTH_TOKEN",
        "TFACTORY_VERIFY_OAUTH_SECRET_NAME",
        "TFACTORY_VERIFY_OAUTH_SECRET_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


def _env_of(manifest_or_cfg):
    c = manifest_or_cfg["spec"]["template"]["spec"]["containers"][0]
    return c["env"]


def test_manifest_injects_oauth_via_secret_ref(monkeypatch):
    # Preferred path: a configured Secret name → secretKeyRef, NO literal token.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("TFACTORY_VERIFY_OAUTH_SECRET_NAME", "tfactory-claude-oauth")
    env = _env_of(build_verify_job_manifest(_cfg()))
    tok = next(e for e in env if e["name"] == "CLAUDE_CODE_OAUTH_TOKEN")
    assert "value" not in tok  # no literal token in the manifest
    ref = tok["valueFrom"]["secretKeyRef"]
    assert ref["name"] == "tfactory-claude-oauth"
    assert ref["key"] == "oauth-token"  # default key


def test_manifest_secret_ref_key_overridable(monkeypatch):
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("TFACTORY_VERIFY_OAUTH_SECRET_NAME", "s")
    monkeypatch.setenv("TFACTORY_VERIFY_OAUTH_SECRET_KEY", "claude-token")
    env = _env_of(build_verify_job_manifest(_cfg()))
    ref = next(e for e in env if e["name"] == "CLAUDE_CODE_OAUTH_TOKEN")["valueFrom"]
    assert ref["secretKeyRef"]["key"] == "claude-token"


def test_manifest_injects_resolved_oauth_value_when_no_secret(monkeypatch):
    # Fallback: no Secret configured → resolve via core.auth and set as an env
    # VALUE (still env, never argv). The token comes from the pod env here.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-deadbeef")
    env = _env_of(build_verify_job_manifest(_cfg()))
    tok = next(e for e in env if e["name"] == "CLAUDE_CODE_OAUTH_TOKEN")
    assert tok["value"] == "sk-ant-oat01-deadbeef"
    assert "valueFrom" not in tok


def test_manifest_omits_oauth_when_unresolvable(monkeypatch):
    # No Secret, no resolvable token → the entry is omitted (the Job fails closed
    # inside with 'No OAuth token found' rather than getting a blank/poison value).
    _clear_oauth_env(monkeypatch)
    monkeypatch.setattr(vd, "_resolve_oauth_token", lambda: None)
    env = _env_of(build_verify_job_manifest(_cfg()))
    assert all(e["name"] != "CLAUDE_CODE_OAUTH_TOKEN" for e in env)


def test_oauth_token_never_appears_in_argv(monkeypatch):
    # SECURITY: the resolved token must be in the env ONLY, never on the command
    # line (cf. the separate PAT-in-argv leak #477).
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-secret-xyz")
    m = build_verify_job_manifest(_cfg())
    cmd = m["spec"]["template"]["spec"]["containers"][0]["command"]
    assert all("sk-ant-oat01-secret-xyz" not in part for part in cmd)


def test_secret_ref_token_value_never_in_manifest(monkeypatch):
    # With a secretKeyRef the literal token is nowhere in the rendered manifest.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("TFACTORY_VERIFY_OAUTH_SECRET_NAME", "s")
    # Even if a token is ALSO resolvable, the secretKeyRef path wins → no literal.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-should-not-leak")
    import json as _json

    rendered = _json.dumps(build_verify_job_manifest(_cfg()))
    assert "sk-ant-oat01-should-not-leak" not in rendered


def test_manifest_passes_through_sdk_provider_env(monkeypatch):
    # Custom endpoint + model overrides forwarded so the Job resolves as in-pod.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.example/v1")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "claude-opus-4-8")
    env = {
        e["name"]: e.get("value") for e in _env_of(build_verify_job_manifest(_cfg()))
    }
    assert env["ANTHROPIC_BASE_URL"] == "https://proxy.example/v1"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-opus-4-8"


def test_manifest_forwards_non_claude_provider_env(monkeypatch):
    # A verify routed to a NON-Claude model needs that provider's env too — the
    # evaluator routes by model (openai/gemini/ollama/github). Claude-only
    # injection would break any non-Claude verify. Forward the full set.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-123")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://ollama.example/v1")
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "ock-456")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-789")
    monkeypatch.setenv("GOOGLE_API_KEY", "goog-789")
    monkeypatch.setenv("OLLAMA_API_KEY", "oll-000")
    monkeypatch.setenv("OLLAMA_CLOUD_BASE_URL", "https://ollama.cloud")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_zzz")
    monkeypatch.setenv("GITHUB_MODELS_DEFAULT", "openai/gpt-4.1")
    monkeypatch.setenv("QA_LLM_PROVIDER", "openai")
    env = {
        e["name"]: e.get("value") for e in _env_of(build_verify_job_manifest(_cfg()))
    }
    assert env["OPENAI_API_KEY"] == "sk-openai-123"
    assert env["OPENAI_COMPATIBLE_BASE_URL"] == "https://ollama.example/v1"
    assert env["OPENAI_COMPATIBLE_API_KEY"] == "ock-456"
    assert env["GEMINI_API_KEY"] == "gem-789"
    assert env["GOOGLE_API_KEY"] == "goog-789"
    assert env["OLLAMA_API_KEY"] == "oll-000"
    assert env["OLLAMA_CLOUD_BASE_URL"] == "https://ollama.cloud"
    assert env["GITHUB_TOKEN"] == "ghp_zzz"
    assert env["GITHUB_MODELS_DEFAULT"] == "openai/gpt-4.1"
    assert env["QA_LLM_PROVIDER"] == "openai"


def test_manifest_forwards_ci_native_lane_env(monkeypatch):
    # #1649: the opt-in flag and timeout reach the Job as plain (non-secret) values.
    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    monkeypatch.setenv("TFACTORY_CI_NATIVE_TIMEOUT_S", "90")
    env = {
        e["name"]: e.get("value") for e in _env_of(build_verify_job_manifest(_cfg()))
    }
    assert env["TFACTORY_CI_NATIVE_LANE"] == "1"
    assert env["TFACTORY_CI_NATIVE_TIMEOUT_S"] == "90"


def test_manifest_forwards_gemini_workspace_trust(monkeypatch):
    # #871: the gemini/antigravity CLI exits before any API call in an
    # "untrusted" workspace. providers/gemini_agentic.py spawns that CLI as a
    # subprocess of the Job, so the API key alone is not enough — the trust flag
    # has to reach the Job's env or the Gemini verify leg stalls silently.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "gem-789")
    monkeypatch.setenv("GEMINI_CLI_TRUST_WORKSPACE", "true")
    env = {
        e["name"]: e.get("value") for e in _env_of(build_verify_job_manifest(_cfg()))
    }
    assert env["GEMINI_CLI_TRUST_WORKSPACE"] == "true"


def test_gemini_workspace_trust_absent_when_unset(monkeypatch):
    # Forwarded only when set on the pod — no invented default.
    _clear_oauth_env(monkeypatch)
    monkeypatch.delenv("GEMINI_CLI_TRUST_WORKSPACE", raising=False)
    env = {e["name"] for e in _env_of(build_verify_job_manifest(_cfg()))}
    assert "GEMINI_CLI_TRUST_WORKSPACE" not in env


def test_manifest_provider_secrets_via_secret_ref(monkeypatch):
    # With an env-Secret configured, provider SECRETS (keys/tokens) source via
    # secretKeyRef (no literal in the manifest); non-secret config stays a value.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv(
        "TFACTORY_VERIFY_PROVIDER_SECRET_NAME", "tfactory-provider-creds"
    )
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://ollama.example/v1")
    env = {e["name"]: e for e in _env_of(build_verify_job_manifest(_cfg()))}
    oai = env["OPENAI_API_KEY"]  # secret → ref even though not set on the pod
    ref = oai["valueFrom"]["secretKeyRef"]
    assert ref["name"] == "tfactory-provider-creds"
    assert ref["key"] == "openai-api-key"
    assert ref["optional"] is True
    assert "value" not in oai
    # non-secret config still forwarded as a plain value
    assert env["OPENAI_COMPATIBLE_BASE_URL"]["value"] == "https://ollama.example/v1"


def test_provider_secret_value_never_in_manifest(monkeypatch):
    # SECURITY: with the env-Secret path the literal provider key is nowhere in
    # the rendered manifest, even if also set on the pod env.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", "s")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-should-not-leak")
    import json as _json

    rendered = _json.dumps(build_verify_job_manifest(_cfg()))
    assert "sk-openai-should-not-leak" not in rendered


def test_manifest_excludes_anthropic_api_key(monkeypatch):
    # ANTHROPIC_API_KEY is never forwarded (auth.py never falls back to it —
    # forwarding would risk silent API billing).
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-should-not-forward")
    env = _env_of(build_verify_job_manifest(_cfg()))
    assert all(e["name"] != "ANTHROPIC_API_KEY" for e in env)


def test_manifest_omits_sdk_env_when_unset(monkeypatch):
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)
    env_names = {e["name"] for e in _env_of(build_verify_job_manifest(_cfg()))}
    assert "ANTHROPIC_BASE_URL" not in env_names
    assert "ANTHROPIC_MODEL" not in env_names


def test_manifest_keeps_completion_settings_in_the_web_process(monkeypatch):
    settings = {
        "APP_COMPLETION_RELAY_ENABLED": "true",
        "APP_API_TOKEN": "web-only-test-token",
        "TFACTORY_COMPLETION_OUTBOX": "true",
        "TFACTORY_COMPLETION_WEBHOOK": "https://sink.invalid/events",
        "TFACTORY_COMPLETION_WEBHOOK_TIMEOUT": "5",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    manifest = build_verify_job_manifest(_cfg())
    assert set(settings).isdisjoint(e["name"] for e in _env_of(manifest))
    assert settings["APP_API_TOKEN"] not in repr(manifest)
    assert settings["TFACTORY_COMPLETION_WEBHOOK"] not in repr(manifest)


async def test_dispatch_propagates_oauth_env_to_applied_job(
    monkeypatch, store, spec_dir
):
    # End-to-end: the applied verify Job manifest carries the OAuth credential the
    # evaluator needs — the round-4 fix for the 'No OAuth token found' Failed Job.
    _clear_oauth_env(monkeypatch)
    monkeypatch.setenv("TFACTORY_IMAGE", _RUNTIME_IMAGE)
    monkeypatch.setenv("TFACTORY_VERIFY_OAUTH_SECRET_NAME", "tfactory-claude-oauth")
    sandbox = _FakeSandbox(namespace="factory")
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="proj:046",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        sandbox=sandbox,
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    _, manifest = apply.calls[0]
    env = _env_of(manifest)
    tok = next(e for e in env if e["name"] == "CLAUDE_CODE_OAUTH_TOKEN")
    assert tok["valueFrom"]["secretKeyRef"]["name"] == "tfactory-claude-oauth"


async def test_pack_failure_marks_environment_without_applying(
    monkeypatch, store, tmp_path
):
    spec = _spec_ws(tmp_path)
    monkeypatch.setattr(vd, "_pack_workspace_for", lambda **_kw: None)
    apply = _RecordingApply()
    with pytest.raises(vd.VerifyWorkspacePackError, match="failure_kind=environment"):
        await vd.dispatch_verify_job(
            job_id="pack-failed",
            spec_dir=spec,
            project_dir=spec / ".worktree",
            sandbox=_FakeSandbox(),
            store=store,
            apply_fn=apply,
        )
    assert apply.calls == []
    row = await store.get("pack-failed")
    assert row["lifecycle_state"] == "stuck"
    assert "failure_kind=environment" in row["error"]
    status = json.loads((spec / "status.json").read_text())
    assert status["status"] == "failed"
    assert status["phase"] == "verify_workspace_pack_failed"
    assert status["verify"] == "not_run"
    assert status["failure_kind"] == "environment"
    assert "failure_kind=environment" in status["reaped_reason"]


@pytest.mark.parametrize(
    "failure", ["store", "workspace", "workspace_changed", "row_changed"]
)
async def test_dispatch_refuses_incomplete_or_superseded_registration(
    store, tmp_path, monkeypatch, failure
):
    spec = _dispatch_spec(tmp_path)
    job_id = "proj:register"
    previous = await _dispatch(store, job_id, spec)
    status_path = spec / "status.json"
    original_status = status_path.read_bytes()
    ref_path = spec / vd.SPEC_WORKER_REF_FILE
    replacement = dict(previous.worker_ref, dispatch_id="replacement")
    record = vd._record_spec_worker_ref
    get = store.get

    async def fail_update(*args, **kwargs):
        raise OSError("store unavailable")

    def write_workspace(path, ref, *, expected):
        if failure == "workspace":
            raise PermissionError("read-only workspace")
        if failure == "workspace_changed":
            record(path, replacement)
        record(path, ref, expected=expected)

    reads = 0

    async def replace_before_readback(key):
        nonlocal reads
        reads += 1
        if reads == 2:
            await store.update_status(
                job_id, service_status="queued", worker_ref=replacement
            )
        return await get(key)

    if failure == "store":
        monkeypatch.setattr(store, "update_status", fail_update)
    elif failure == "row_changed":
        monkeypatch.setattr(store, "get", replace_before_readback)
    else:
        monkeypatch.setattr(vd, "_record_spec_worker_ref", write_workspace)

    apply = _RecordingApply()
    with pytest.raises(vd.VerifyWorkspacePackError, match="failure_kind=environment"):
        await vd.dispatch_verify_job(
            job_id=job_id,
            spec_dir=spec,
            project_dir=tmp_path,
            sandbox=_FakeSandbox(),
            store=store,
            apply_fn=apply,
        )
    assert not apply.calls
    assert status_path.read_bytes() == original_status
    row = await get(job_id)
    if failure == "row_changed":
        assert row["worker_ref"] == replacement and row["lifecycle_state"] == "queued"
    elif failure == "store":
        assert (
            row["worker_ref"] == previous.worker_ref
            and row["lifecycle_state"] == "queued"
        )
        assert json.loads(ref_path.read_text()) == previous.worker_ref
    else:
        assert row["lifecycle_state"] == "stuck"
        assert json.loads(ref_path.read_text()) == (
            replacement if failure == "workspace_changed" else previous.worker_ref
        )


async def test_dispatch_falls_back_when_sandbox_unconfigured(monkeypatch, store):
    # No TFACTORY_NIX_RUNNER_IMAGE → nix_runner_from_env() is None → None.
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    result = await vd.dispatch_verify_job(
        job_id="j1",
        spec_dir=Path("/home/nonroot/.tfactory/ws/spec"),
        project_dir=Path("/home/nonroot/.tfactory/ws"),
        store=store,
    )
    assert result is None
    # No row was created (we never got far enough to record).
    assert await store.get("j1") is None


async def test_dispatch_records_queued_row_with_k8s_worker_ref(store, spec_dir):
    sandbox = _FakeSandbox(namespace="factory")
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="proj:042-verify",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        correlation_key=99,
        sandbox=sandbox,
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    assert result.job_name == verify_job_name("proj:042-verify")
    assert result.job_name.startswith("factory-tfactory-")
    assert result.worker_ref["kind"] == "k8s-job"
    assert result.worker_ref["job_name"] == result.job_name

    rec = await store.get("proj:042-verify")
    assert rec is not None
    assert rec["lifecycle_state"] == "queued"
    disk_ref = json.loads((spec_dir / vd.SPEC_WORKER_REF_FILE).read_text())
    assert rec["worker_ref"] == disk_ref == result.worker_ref
    annotations = apply.calls[0][1]["metadata"]["annotations"]
    assert annotations[job_dispatch.JOB_ID_ANNOTATION] == rec["job_id"]
    assert annotations[vd._ATTEMPT_ANNOTATION] == disk_ref["dispatch_id"]
    assert rec["correlation_key"] == "99"


async def test_dispatch_applies_the_verify_job_manifest(monkeypatch, store, spec_dir):
    # The dispatch must actually create the Job (#466: it never did before the
    # wiring fix). The applied manifest is the verify-orchestration Job, on the
    # RUNTIME image (not the thin nix runner), running the pipeline directly with
    # the backend on PYTHONPATH — the #466 ModuleNotFoundError fix.
    monkeypatch.setenv("TFACTORY_IMAGE", _RUNTIME_IMAGE)
    monkeypatch.delenv("APP_BACKEND_PATH", raising=False)
    sandbox = _FakeSandbox(namespace="factory")
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="proj:042",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        sandbox=sandbox,
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    assert len(apply.calls) == 1
    ns, manifest = apply.calls[0]
    assert ns == "factory"
    assert manifest["kind"] == "Job"
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    # The orchestration Job runs the TFactory RUNTIME image, NOT the nix runner.
    assert container["image"] == _RUNTIME_IMAGE
    cmd = container["command"][2]
    assert "python -m agents.verify_pipeline" in cmd
    # No outer nix develop: the orchestration runs the pipeline directly; the lanes
    # it spawns nix-develop. (Without this the Job tried to nix the SUT toolchain.)
    assert "nix develop" not in cmd
    # Backend on PYTHONPATH so `agents` imports (the #466 ModuleNotFoundError fix).
    env = {e["name"]: e["value"] for e in container["env"]}
    assert _BACKEND_PATH in env["PYTHONPATH"].split(":")


async def test_dispatch_does_not_fall_back_to_inpod_when_apply_fails(store, spec_dir):
    # A cluster gap leaves the attempt to the reconciler. ``None`` would verify
    # in the server container and get it restarted (#1850).
    apply = _RecordingApply(fail=True)
    result = await vd.dispatch_verify_job(
        job_id="proj:043",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        sandbox=_FakeSandbox(namespace="factory"),
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    assert len(apply.calls) == 1


def _dispatch_spec(tmp_path, status="generated"):
    # Under the data root's layout, where the packed restore looks for specs.
    spec = tmp_path / "workspaces" / "p" / "specs" / "verify"
    spec.mkdir(parents=True)
    (spec / "status.json").write_text(
        json.dumps({"status": status, "phase": "gen_functional_complete"})
    )
    return spec


async def test_dispatch_marks_status_before_apply_and_keeps_it(store, tmp_path):
    spec = _dispatch_spec(tmp_path)
    apply = _RecordingApply()
    observed = []

    async def apply_fn(namespace, manifest):
        observed.append(json.loads((spec / "status.json").read_text()))
        await apply(namespace, manifest)

    result = await vd.dispatch_verify_job(
        job_id="status-before-apply",
        spec_dir=spec,
        project_dir=tmp_path,
        sandbox=_FakeSandbox(data_root=str(tmp_path)),
        store=store,
        apply_fn=apply_fn,
    )
    assert result is not None
    assert len(apply.calls) == 1
    assert (observed[0]["status"], observed[0]["phase"]) == (
        "evaluating",
        "verify_job_running",
    )
    after = json.loads((spec / "status.json").read_text())
    assert (after["status"], after["phase"]) == ("evaluating", "verify_job_running")


async def test_dispatch_leaves_terminal_status_untouched(store, tmp_path):
    spec = _dispatch_spec(tmp_path, status="triaged")
    result = await vd.dispatch_verify_job(
        job_id="terminal-before-apply",
        spec_dir=spec,
        project_dir=tmp_path,
        sandbox=_FakeSandbox(data_root=str(tmp_path)),
        store=store,
        apply_fn=_RecordingApply(),
    )
    assert result is not None
    after = json.loads((spec / "status.json").read_text())
    assert (after["status"], after["phase"]) == ("triaged", "gen_functional_complete")


class _ApiError(Exception):
    def __init__(self, status):
        self.status = status


@pytest.fixture
def completions(monkeypatch):
    sends = []
    monkeypatch.setattr(
        "agents.workspace_status._send_completion",
        lambda _spec_dir, status: sends.append(status["status"]),
    )
    return sends


async def test_uncertain_create_error_is_ended_by_the_reconciler(
    store, tmp_path, monkeypatch, completions
):
    spec = _dispatch_spec(tmp_path)
    # No object storage here: one failed restore decides there is no result.
    monkeypatch.setenv(vw.ENV_RESTORE_MAX_ATTEMPTS, "1")

    async def apply(_namespace, _manifest):
        raise _ApiError(500)

    async def gone(_namespace, _name):
        return False, False, False

    result = await vd.dispatch_verify_job(
        job_id="create-500",
        spec_dir=spec,
        project_dir=tmp_path,
        sandbox=_FakeSandbox(data_root=str(tmp_path)),
        store=store,
        apply_fn=apply,
    )
    tick = partial(
        vd.reconcile_and_reap_once,
        store=store,
        probe_fn=gone,
        data_root=str(tmp_path),
    )
    await tick()
    status = json.loads((spec / "status.json").read_text())
    assert (status["status"], status["phase"]) == ("evaluating", "verify_job_running")
    assert completions == []

    until = result.worker_ref["create_pending_until"]
    monkeypatch.setattr(vd, "_wall_time", lambda: until + 1)
    await tick()
    await tick()
    await asyncio.sleep(0.05)
    assert json.loads((spec / "status.json").read_text())["status"] == "failed"
    assert completions == ["failed"]


async def test_create_failure_leaves_a_terminal_status_untouched(store, tmp_path):
    spec = _dispatch_spec(tmp_path)
    reaped = {"status": "failed", "phase": "verify_job_reaped"}

    async def apply(_namespace, _manifest):
        (spec / "status.json").write_text(json.dumps(reaped))
        raise _ApiError(409)

    await vd.dispatch_verify_job(
        job_id="terminal-during-create",
        spec_dir=spec,
        project_dir=tmp_path,
        sandbox=_FakeSandbox(data_root=str(tmp_path)),
        store=store,
        apply_fn=apply,
    )
    assert json.loads((spec / "status.json").read_text()) == reaped


class _JobCluster:
    """One namespace of Jobs, with the name and uid rules of the real API."""

    def __init__(self, held=None):
        self.held = held
        self.creates = 0
        self.deletes = []
        self.errors = {}  # verb -> status it fails with
        self.reads_until_gone = 1
        self.taken_after_delete = None

    async def batch(self):
        async def close():
            return None

        return SimpleNamespace(close=close), self

    def _fail(self, verb):
        if verb in self.errors:
            raise _ApiError(self.errors[verb])

    async def create_namespaced_job(self, _namespace, manifest):
        self.creates += 1
        if self.held is not None:
            raise _ApiError(409)
        self.held = SimpleNamespace(
            metadata=SimpleNamespace(
                uid="new", annotations=manifest["metadata"]["annotations"]
            ),
            status=None,
        )

    async def read_namespaced_job(self, _name, _namespace):
        self._fail("read")
        if self.deletes:
            if self.reads_until_gone == 0:
                self.held = self.taken_after_delete
            self.reads_until_gone -= 1
        if self.held is None:
            raise _ApiError(404)
        return self.held

    async def delete_namespaced_job(self, _name, _namespace, body):
        self.deletes.append(body)
        if self.errors.get("delete") == 404:
            self.held = None
        self._fail("delete")


def _held_job(owner="rerun", *conditions, succeeded=None, status="True"):
    annotations = job_dispatch.job_annotations(owner) if owner else None
    return SimpleNamespace(
        metadata=SimpleNamespace(uid="old", annotations=annotations),
        status=SimpleNamespace(
            succeeded=succeeded,
            conditions=[SimpleNamespace(type=c, status=status) for c in conditions],
        ),
    )


async def _rerun_against(cluster, store, tmp_path, monkeypatch):
    spec = _dispatch_spec(tmp_path)
    monkeypatch.setattr(vd, "_k8s_batch", cluster.batch)
    monkeypatch.setattr(vd, "_REPLACE_POLL_SECONDS", 0)
    result = await vd.dispatch_verify_job(
        job_id="rerun",
        spec_dir=spec,
        project_dir=tmp_path,
        sandbox=_FakeSandbox(data_root=str(tmp_path)),
        store=store,
    )
    assert result is not None  # never the in-container fallback
    return spec, result


@pytest.mark.parametrize("condition", ["Complete", "Failed"])
@pytest.mark.parametrize("delete_status", [None, 404])
async def test_rerun_replaces_the_finished_job(
    store, tmp_path, monkeypatch, completions, condition, delete_status
):
    cluster = _JobCluster(_held_job("rerun", condition))
    if delete_status:
        cluster.errors["delete"] = delete_status
    spec, result = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    assert cluster.deletes == [
        {"propagationPolicy": "Background", "preconditions": {"uid": "old"}}
    ]
    assert cluster.creates == 2
    attempt = cluster.held.metadata.annotations[vd._ATTEMPT_ANNOTATION]
    assert attempt == result.worker_ref["dispatch_id"]
    assert json.loads((spec / "status.json").read_text())["status"] == "evaluating"
    assert completions == []


@pytest.mark.parametrize(
    "held",
    [
        _held_job("rerun"),
        _held_job("rerun", succeeded=1),
        _held_job("rerun", "Complete", status="False"),
        _held_job("other-task", "Failed"),
        _held_job(None, "Complete"),
    ],
    ids=["running", "no-condition", "false-condition", "foreign", "no-owner"],
)
async def test_rerun_fails_once_when_the_name_is_held(
    store, tmp_path, monkeypatch, completions, held
):
    cluster = _JobCluster(held)
    spec, result = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    until = result.worker_ref["create_pending_until"]
    monkeypatch.setattr(vd, "_wall_time", lambda: until + 1)
    for _ in range(2):
        await vd.reconcile_and_reap_once(store=store, data_root=str(tmp_path))
    await asyncio.sleep(0.05)
    assert (cluster.creates, cluster.deletes, cluster.held) == (1, [], held)
    assert json.loads((spec / "status.json").read_text())["status"] == "failed"
    assert (await store.get("rerun"))["lifecycle_state"] == "stuck"
    assert completions == ["failed"]


@pytest.mark.parametrize(
    ("verb", "status"), [("read", 500), ("delete", 409), ("delete", 500)]
)
async def test_failed_clean_up_ends_the_rerun(
    store, tmp_path, monkeypatch, completions, verb, status
):
    cluster = _JobCluster(_held_job("rerun", "Complete"))
    cluster.errors[verb] = status
    spec, _ = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    await asyncio.sleep(0.05)
    assert cluster.creates == 1
    assert json.loads((spec / "status.json").read_text())["status"] == "failed"
    assert completions == ["failed"]


async def test_another_job_that_takes_the_name_is_kept(
    store, tmp_path, monkeypatch, completions
):
    cluster = _JobCluster(_held_job("rerun", "Complete"))
    cluster.taken_after_delete = _held_job("rerun", "Complete")
    cluster.taken_after_delete.metadata.uid = "third"
    spec, _ = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    await asyncio.sleep(0.05)
    assert (cluster.creates, len(cluster.deletes)) == (2, 1)
    assert cluster.held.metadata.uid == "third"
    assert json.loads((spec / "status.json").read_text())["status"] == "failed"
    assert completions == ["failed"]


async def test_name_freed_before_the_read_creates_again(store, tmp_path, monkeypatch):
    cluster = _JobCluster(_held_job("rerun", "Complete"))

    async def read(_name, _namespace):
        cluster.held = None
        raise _ApiError(404)

    monkeypatch.setattr(cluster, "read_namespaced_job", read)
    await _rerun_against(cluster, store, tmp_path, monkeypatch)
    assert (cluster.creates, cluster.deletes) == (2, [])
    assert cluster.held.metadata.uid == "new"


async def test_create_that_landed_before_the_conflict_counts(
    store, tmp_path, monkeypatch, completions
):
    cluster = _JobCluster()
    create = cluster.create_namespaced_job

    async def landed(namespace, manifest):
        await create(namespace, manifest)
        raise _ApiError(409)

    monkeypatch.setattr(cluster, "create_namespaced_job", landed)
    spec, _ = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    assert (cluster.creates, cluster.deletes) == (1, [])
    assert json.loads((spec / "status.json").read_text())["status"] == "evaluating"
    assert completions == []


async def test_a_job_that_never_goes_away_ends_the_rerun(
    store, tmp_path, monkeypatch, completions
):
    # A finalizer can keep a deleted Job. No second create may follow.
    cluster = _JobCluster(_held_job("rerun", "Complete"))
    cluster.reads_until_gone = -1  # never
    monkeypatch.setattr(vd, "_CREATE_REQUEST_SECONDS", 0.5)
    monkeypatch.setattr(vd, "_REPLACE_MARGIN_SECONDS", 0.4)
    spec, _ = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    await asyncio.sleep(0.05)
    assert (cluster.creates, len(cluster.deletes)) == (1, 1)
    assert json.loads((spec / "status.json").read_text())["status"] == "failed"
    assert completions == ["failed"]


@pytest.mark.parametrize("rerun_started", [False, True])
async def test_a_taken_name_is_ended_after_a_store_failure(
    store, tmp_path, monkeypatch, completions, rerun_started
):
    cluster = _JobCluster(_held_job("other-task", "Failed"))

    async def unavailable(*_args, **_kwargs):
        raise OSError("database unavailable")

    with monkeypatch.context() as outage:
        outage.setattr(store, "mark_stuck", unavailable)
        spec, _ = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    path = spec / "status.json"
    assert (json.loads(path.read_text())["status"], completions) == ("evaluating", [])
    if rerun_started:  # the reset keeps the old worker_ref.json until dispatch
        path.write_text('{"status": "pending", "rerun_count": 1}')
    monkeypatch.setattr(vd, "_k8s_batch", cluster.batch)
    for _ in range(2):
        await vd.reconcile_and_reap_once(store=store, data_root=str(tmp_path))
    await asyncio.sleep(0.05)
    expected = ("pending", []) if rerun_started else ("failed", ["failed"])
    assert (json.loads(path.read_text())["status"], completions) == expected
    assert (await store.get("rerun"))["lifecycle_state"] == "stuck"
    assert not list((tmp_path / vd._ORPHAN_RETRIES).glob("*.json"))


async def test_a_taken_name_is_ended_without_a_receipt(
    store, tmp_path, monkeypatch, completions
):
    (tmp_path / vd._ORPHAN_RETRIES).write_text("not a directory")
    cluster = _JobCluster(_held_job("other-task", "Failed"))
    spec, _ = await _rerun_against(cluster, store, tmp_path, monkeypatch)
    await asyncio.sleep(0.05)
    assert json.loads((spec / "status.json").read_text())["status"] == "failed"
    assert (await store.get("rerun"))["lifecycle_state"] == "stuck"
    assert completions == ["failed"]


async def test_store_failure_before_the_registration_write_is_reported(
    store, tmp_path, monkeypatch
):
    async def unavailable(*_args, **_kwargs):
        raise OSError("database unavailable")

    monkeypatch.setattr(store, "enqueue", unavailable)
    with pytest.raises(vd.VerifyNotRegisteredError):
        await _rerun_against(_JobCluster(), store, tmp_path, monkeypatch)


# ─── reconcile_verify_job + is_terminal_record ────────────────────────────────


async def test_reconcile_marks_terminal_from_job_state(store):
    await store.enqueue("jt")
    await store.grant_slot("jt")
    # The Job wrote its terminal verdict row (done).
    await store.update_status("jt", service_status="triaged", has_verdict=True)

    rec = await vd.reconcile_verify_job("jt", store=store)
    assert rec is not None
    assert rec["lifecycle_state"] == "done"
    assert is_terminal_record(rec) is True


async def test_reconcile_running_is_not_terminal(store):
    await store.enqueue("jr")
    await store.grant_slot("jr")
    rec = await vd.reconcile_verify_job("jr", store=store)
    assert rec["lifecycle_state"] == "running"
    assert is_terminal_record(rec) is False


def test_is_terminal_record_handles_none():
    assert is_terminal_record(None) is False


# ─── reap_if_orphaned (#464) ──────────────────────────────────────────────────


async def test_reap_marks_vanished_job_stuck(store):
    await store.enqueue("jv")
    await store.update_status("jv", worker_ref={"kind": "k8s-job", "job_name": "jv"})
    await store.grant_slot("jv")  # running, no terminal write
    rec = await vd.reap_if_orphaned(
        "jv",
        expected_worker_ref={"kind": "k8s-job", "job_name": "jv"},
        job_exists=False,
        job_active=False,
        store=store,
    )
    assert rec is not None
    assert rec["lifecycle_state"] == "stuck"
    assert rec["error"]  # never-overclaim: a reaped job carries a reason
    assert "vanished" in rec["error"]


async def test_reap_marks_deadline_exceeded_no_verdict_stuck(store):
    await store.enqueue("jd")
    await store.update_status("jd", worker_ref={"kind": "k8s-job", "job_name": "jd"})
    await store.grant_slot("jd")
    # Job object still present but finished (deadline/backoff) with no verdict.
    rec = await vd.reap_if_orphaned(
        "jd",
        expected_worker_ref={"kind": "k8s-job", "job_name": "jd"},
        job_exists=True,
        job_active=False,
        store=store,
    )
    assert rec is not None
    assert rec["lifecycle_state"] == "stuck"
    assert "no verdict" in rec["error"]


async def test_reap_leaves_terminal_row_untouched(store):
    await store.enqueue("jdone")
    await store.update_status(
        "jdone", worker_ref={"kind": "k8s-job", "job_name": "jdone"}
    )
    await store.grant_slot("jdone")
    await store.update_status("jdone", service_status="triaged", has_verdict=True)
    rec = await vd.reap_if_orphaned(
        "jdone",
        expected_worker_ref={"kind": "k8s-job", "job_name": "jdone"},
        job_exists=False,
        job_active=False,
        store=store,
    )
    assert rec is None  # idempotent — the Job's own terminal write wins
    assert (await store.get("jdone"))["lifecycle_state"] == "done"


async def test_reap_leaves_running_job_untouched(store):
    await store.enqueue("jrun")
    await store.update_status(
        "jrun", worker_ref={"kind": "k8s-job", "job_name": "jrun"}
    )
    await store.grant_slot("jrun")
    rec = await vd.reap_if_orphaned(
        "jrun",
        expected_worker_ref={"kind": "k8s-job", "job_name": "jrun"},
        job_exists=True,
        job_active=True,
        store=store,
    )
    assert rec is None  # still running — nothing to reap
    assert (await store.get("jrun"))["lifecycle_state"] == "running"


async def test_reap_no_row_is_noop(store):
    assert (
        await vd.reap_if_orphaned(
            "ghost",
            expected_worker_ref={"kind": "k8s-job", "job_name": "ghost"},
            job_exists=False,
            job_active=False,
            store=store,
        )
        is None
    )


# ─── control-plane reconcile + reap tick (the wired loop's body) ──────────────


async def _probe(_results):
    async def _fn(namespace, job_name):
        return _results.get(job_name, (True, True))

    return _fn


async def _dispatch(store, job_id, spec_dir, correlation_key=None):
    return await vd.dispatch_verify_job(
        job_id=job_id,
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        correlation_key=correlation_key,
        sandbox=_FakeSandbox(),
        store=store,
        apply_fn=_RecordingApply(),
    )


async def test_reconcile_tick_reaps_vanished_dispatched_job(
    store, spec_dir, monkeypatch
):
    d = await _dispatch(store, "proj:100", spec_dir)
    assert d is not None
    monkeypatch.setattr(
        vd, "_wall_time", lambda: d.worker_ref["create_pending_until"] + 1
    )
    job_name = d.job_name
    probe_fn = await _probe({job_name: (False, False)})  # Job gone, row still active

    reaped = await vd.reconcile_and_reap_once(store=store, probe_fn=probe_fn)
    assert reaped == 1
    rec = await store.get("proj:100")
    assert rec["lifecycle_state"] == "stuck"
    assert "vanished" in (rec["error"] or "")


async def test_reconcile_defers_legacy_404_without_a_stored_namespace(store, tmp_path):
    job_id = "legacy-no-namespace"
    await store.enqueue(job_id)
    await store.update_status(
        job_id,
        service_status="running",
        worker_ref={"kind": "k8s-job", "job_name": job_id},
    )

    calls = []

    async def probe(namespace, job_name):
        calls.append((namespace, job_name))
        return False, False

    assert not await vd.reconcile_and_reap_once(
        store=store, probe_fn=probe, data_root=str(tmp_path)
    )
    assert calls == [("factory", job_id)]
    assert (await store.get(job_id))["lifecycle_state"] == "running"


async def test_reconcile_keeps_same_job_id_redispatched_during_probe(
    store, tmp_path, monkeypatch
):
    job_id = "proj:redispatch"
    spec = _dispatch_spec(tmp_path, status="generated")
    completions = []
    monkeypatch.setattr(
        "agents.workspace_status._send_completion",
        lambda _, snapshot: completions.append(snapshot["status"]),
    )

    async def dispatch():
        return await vd.dispatch_verify_job(
            job_id=job_id,
            spec_dir=spec,
            project_dir=tmp_path,
            sandbox=_FakeSandbox(data_root=str(tmp_path)),
            store=store,
            apply_fn=_RecordingApply(),
        )

    original = await dispatch()
    probed_ref = (await store.get(job_id))["worker_ref"]
    monkeypatch.setattr(
        vd, "_wall_time", lambda: probed_ref["create_pending_until"] + 1
    )
    replacement = None

    async def redispatch_before_probe_returns(namespace, name):
        nonlocal replacement
        assert (namespace, name) == (probed_ref["namespace"], original.job_name)
        await dispatch()
        replacement = await store.get(job_id)
        return False, False

    count = await vd.reconcile_and_reap_once(
        store=store, probe_fn=redispatch_before_probe_returns, data_root=str(tmp_path)
    )
    assert replacement is not None and replacement["lifecycle_state"] == "queued"
    assert await store.get(job_id) == replacement
    assert replacement["worker_ref"] != probed_ref
    workspace_ref = json.loads((spec / vd.SPEC_WORKER_REF_FILE).read_text())
    assert workspace_ref == replacement["worker_ref"]
    assert json.loads((spec / "status.json").read_text())["status"] == "evaluating"
    assert count == 0
    assert completions == []


async def test_reconcile_404_defers_while_kubernetes_create_is_in_flight(
    store, tmp_path
):
    job_id = "proj:creating"
    spec = _dispatch_spec(tmp_path, status="generated")

    async def create(namespace, manifest):
        async def not_visible_yet(probe_namespace, job_name):
            assert (probe_namespace, job_name) == (
                namespace,
                manifest["metadata"]["name"],
            )
            return False, False

        assert (
            await vd.reconcile_and_reap_once(
                store=store, probe_fn=not_visible_yet, data_root=str(tmp_path)
            )
            == 0
        )
        assert (await store.get(job_id))["lifecycle_state"] == "queued"

    dispatch = await vd.dispatch_verify_job(
        job_id=job_id,
        spec_dir=spec,
        project_dir=tmp_path,
        sandbox=_FakeSandbox(data_root=str(tmp_path)),
        store=store,
        apply_fn=create,
    )
    assert dispatch is not None
    assert json.loads((spec / "status.json").read_text())["status"] == "evaluating"


@pytest.mark.parametrize(
    ("owner", "attempt", "error_status", "expected_state"),
    [
        ("proj:owner", "current", None, "stuck"),
        ("proj:owner", "previous", None, "queued"),
        ("proj:owner", "legacy", None, "stuck"),
        ("proj:owner", None, None, "queued"),
        ("proj:other", "current", None, "queued"),
        (None, None, None, "queued"),
        (None, None, 404, "stuck"),
        (None, None, 500, "queued"),
    ],
)
async def test_reconcile_tick_probes_job_ownership(
    monkeypatch, store, tmp_path, spec_dir, owner, attempt, error_status, expected_state
):
    dispatched = await _dispatch(store, "proj:owner", spec_dir)
    monkeypatch.setattr(
        vd, "_wall_time", lambda: dispatched.worker_ref["create_pending_until"] + 1
    )
    annotations = job_dispatch.job_annotations(owner) if owner else {}
    if attempt == "legacy":
        legacy = dict(dispatched.worker_ref)
        del legacy["dispatch_id"]
        await store.update_status("proj:owner", worker_ref=legacy)
        vd._record_spec_worker_ref(spec_dir, legacy)
    elif attempt:
        annotations[vd._ATTEMPT_ANNOTATION] = (
            dispatched.worker_ref["dispatch_id"] if attempt == "current" else attempt
        )
    reads = []

    class _ApiError(Exception):
        def __init__(self, status):
            self.status = status

    class _Batch:
        async def read_namespaced_job(self, name, namespace):
            reads.append((name, namespace))
            if error_status is not None:
                raise _ApiError(error_status)
            return SimpleNamespace(
                metadata=SimpleNamespace(annotations=annotations),
                status=SimpleNamespace(
                    conditions=[SimpleNamespace(type="Failed", status="True")]
                ),
            )

    class _Api:
        async def close(self):
            pass

    async def _batch():
        return _Api(), _Batch()

    monkeypatch.setattr(vd, "_k8s_batch", _batch)
    assert await vd.reconcile_and_reap_once(store=store, data_root=str(tmp_path)) == (
        1 if expected_state == "stuck" else 0
    )
    assert (await store.get("proj:owner"))["lifecycle_state"] == expected_state
    assert reads == [(dispatched.job_name, "factory")]


async def test_reconcile_tick_leaves_running_job(store, spec_dir):
    d = await _dispatch(store, "proj:101", spec_dir)
    probe_fn = await _probe({d.job_name: (True, True)})  # still active
    reaped = await vd.reconcile_and_reap_once(store=store, probe_fn=probe_fn)
    assert reaped == 0
    assert (await store.get("proj:101"))["lifecycle_state"] == "queued"


async def test_reconcile_tick_skips_terminal_row(store, spec_dir):
    await _dispatch(store, "proj:102", spec_dir)
    # The Job wrote its terminal verdict row (done) — the tick must not touch it.
    await store.update_status("proj:102", service_status="triaged", has_verdict=True)
    probe_fn = await _probe({})  # default (exists, active) — irrelevant once terminal
    reaped = await vd.reconcile_and_reap_once(store=store, probe_fn=probe_fn)
    assert reaped == 0
    assert (await store.get("proj:102"))["lifecycle_state"] == "done"


async def test_reconcile_tick_ignores_non_k8s_rows(store):
    # An in-pod verify row (no k8s-job worker_ref) is not the loop's concern.
    await store.enqueue("inpod-1")
    await store.grant_slot("inpod-1")
    reaped = await vd.reconcile_and_reap_once(store=store, probe_fn=await _probe({}))
    assert reaped == 0
    assert (await store.get("inpod-1"))["lifecycle_state"] == "running"


# ─── #466: the verify Job runs on the runtime image, not the thin nix runner ───
#
# The orchestration Job runs `python -m agents.verify_pipeline` — the TFactory
# backend — so it MUST land on an image that ships `agents`. Running it on the
# thin nix runner died `ModuleNotFoundError: No module named 'agents'`. It does
# NOT nix-develop (the lanes it spawns do); the SUT toolchain is a per-lane Job
# concern, not an orchestration concern. (mirrors AIFactory #686.)


async def test_dispatch_uses_runtime_image_not_nix_runner(monkeypatch, store, spec_dir):
    # The applied verify Job runs on the TFACTORY_IMAGE (runtime, ships agents),
    # NOT the sandbox's thin nix-runner image — the #466 ModuleNotFoundError fix.
    monkeypatch.setenv("TFACTORY_IMAGE", _RUNTIME_IMAGE)
    sandbox = _FakeSandbox(namespace="factory")  # sandbox.image is the nix runner
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="proj:042",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        sandbox=sandbox,
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    _, manifest = apply.calls[0]
    container = manifest["spec"]["template"]["spec"]["containers"][0]
    assert container["image"] == _RUNTIME_IMAGE
    assert container["image"] != sandbox.image  # not the thin nix runner


async def test_dispatch_verify_image_override_is_honored(monkeypatch, store, spec_dir):
    # An explicit TFACTORY_VERIFY_IMAGE override wins for the verify Job.
    override = "ghcr.io/x/tfactory-verify:pinned"
    monkeypatch.setenv("TFACTORY_VERIFY_IMAGE", override)
    monkeypatch.setenv("TFACTORY_IMAGE", _RUNTIME_IMAGE)
    sandbox = _FakeSandbox(namespace="factory")
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="proj:044",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        sandbox=sandbox,
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    _, manifest = apply.calls[0]
    assert manifest["spec"]["template"]["spec"]["containers"][0]["image"] == override


async def test_dispatch_runs_pipeline_directly_no_nix_develop(
    monkeypatch, store, spec_dir
):
    # The orchestration Job runs the pipeline directly (no outer nix develop) — the
    # lanes it spawns nix-develop, not this Job. True even for a nix task: the
    # orchestration only imports + runs the backend; it never touches the SUT
    # toolchain itself.
    monkeypatch.setenv("TFACTORY_IMAGE", _RUNTIME_IMAGE)
    sandbox = _FakeSandbox(namespace="factory")
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="proj:045",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        sandbox=sandbox,
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    _, manifest = apply.calls[0]
    cmd = manifest["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert "nix develop" not in cmd
    assert "python -m agents.verify_pipeline" in cmd


# ─── BUG 1: the dispatch record succeeds across a private loop (no cross-loop) ──


def test_record_dispatch_succeeds_on_a_foreign_loop(tmp_path, monkeypatch, spec_dir):
    """The blocking dispatch path runs on its OWN loop (``asyncio.run`` in a worker
    thread); the durable store write must still succeed (BUG 1: asyncpg "Future
    attached to a different loop" when a main-loop-pinned pooled connection is
    reused from another loop). The fix makes ``_store_for`` open a fresh engine on
    the using loop. We drive the REAL ``DbJobStateStore`` that ``_store_for`` opens
    against a file-backed SQLite DB, across two independent ``asyncio.run`` loops —
    the production call shape — and assert the dispatch records a durable row that a
    later reconcile (on yet another loop) reads and marks terminal.

    (SQLite opens a connection per loop so it cannot reproduce asyncpg's exact
    loop-pinning failure; this test pins the *correct* behaviour the fresh-engine
    fix guarantees — the store write + reconcile succeed across loop boundaries —
    which is what stranded the verify before the fix.)
    """
    db_path = tmp_path / "loop.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")

    # Create the schema once (on a throwaway loop) so the store has a table.
    async def _make_schema() -> None:
        eng = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await eng.dispose()

    asyncio.run(_make_schema())

    sandbox = _FakeSandbox(namespace="factory")
    apply = _RecordingApply()

    # Run the dispatch on a fresh loop — _store_for must open its engine on THIS
    # loop (not reuse a main-loop-pinned one), so the write doesn't raise.
    async def _go() -> object:
        return await vd.dispatch_verify_job(
            job_id="loop:1",
            spec_dir=spec_dir,
            project_dir=spec_dir.parent,
            sandbox=sandbox,
            store=None,  # exercise the real _store_for fresh-engine path
            apply_fn=apply,
        )

    result = asyncio.run(_go())
    assert result is not None  # dispatch recorded + applied without a loop error

    # The durable row landed; reconcile (also on its own loop) can read it and a
    # terminal write marks it done — the reaper/reconciler can now produce a verdict.
    async def _verdict() -> str:
        rec = await vd.reconcile_verify_job("loop:1")
        assert rec is not None
        assert rec["lifecycle_state"] == "queued"
        assert rec["worker_ref"]["kind"] == "k8s-job"
        # The Job writes its terminal row; emulate that write, then reconcile.
        async with vd._store_for(None) as (s, _owned):
            await s.update_status("loop:1", service_status="triaged", has_verdict=True)
        done = await vd.reconcile_verify_job("loop:1")
        return done["lifecycle_state"]

    assert asyncio.run(_verdict()) == "done"


def test_verify_job_sets_workspace_root_env():
    """The verify Job declares the root used to unpack its workspace."""
    m = build_verify_job_manifest(_cfg())
    env = m["spec"]["template"]["spec"]["containers"][0]["env"]
    dr = next((e for e in env if e["name"] == "WORKSPACE_ROOT"), None)
    assert dr is not None and dr["value"] == "/work"  # VerifyJobConfig.mount default


def test_packed_verify_job_does_not_forward_pvc_to_nested_lanes(monkeypatch):
    """#1391: a packed verify Job has no PVC; forwarding the workspaces PVC and
    data root made its nested lane Jobs co-mount the RWO claim (node-pinned) and
    read the PVC copy instead of this Job's emptyDir."""
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.setenv("TFACTORY_WORKSPACES_PVC", "tfactory-data")
    ps = build_verify_job_manifest(_cfg(workspace_uri="s3://b/k"))["spec"]["template"][
        "spec"
    ]
    env = {e["name"]: e.get("value") for e in ps["containers"][0]["env"]}
    assert "TFACTORY_WORKSPACES_PVC" not in env
    assert "TFACTORY_DATA_ROOT" not in env
    assert "TFACTORY_LANE_PACK" not in env
    assert env["TFACTORY_NIX_RUNNER_IMAGE"] == "img:latest"


# ─── #767: a reap must also finish the SPEC, not just the row ─────────────────


def _spec_ws(tmp_path, status="evaluating"):
    d = tmp_path / "specs" / "008-proof"
    d.mkdir(parents=True)
    (d / "status.json").write_text(
        json.dumps({"status": status, "phase": "evaluator_initial_started"})
    )
    return d


async def test_reap_marks_the_spec_failed_not_just_the_row(store, tmp_path):
    """Spec 008's exact shape: Job killed at its deadline, workspace left busy.

    Marking the durable row is invisible to every reader that asks status.json
    whether the spec is done — which is all of them.
    """
    spec = _spec_ws(tmp_path)
    ref = {
        "kind": "k8s-job",
        "job_name": "v",
        "namespace": "factory",
        "job_id": "j767",
        "spec_dir": str(spec),
    }
    vd._record_spec_worker_ref(spec, ref)
    await store.enqueue("j767")
    await store.grant_slot("j767")
    await store.update_status(
        "j767",
        service_status="running",
        has_verdict=False,
        worker_ref=ref,
    )

    rec = await vd.reap_if_orphaned(
        "j767",
        expected_worker_ref=ref,
        job_exists=False,
        job_active=False,
        store=store,
    )
    assert rec is not None and rec["lifecycle_state"] == "stuck"

    after = json.loads((spec / "status.json").read_text())
    assert after["status"] == "failed", after
    assert after["phase"] == "verify_job_reaped", after
    assert "vanished" in after["reaped_reason"], after


async def test_reap_never_overwrites_a_real_verdict(store, tmp_path):
    """The Job's own verdict always wins — a late reap must not clobber it."""
    spec = _spec_ws(tmp_path, status="triaged")
    ref = {
        "kind": "k8s-job",
        "job_name": "v",
        "namespace": "factory",
        "job_id": "j767b",
        "spec_dir": str(spec),
    }
    vd._record_spec_worker_ref(spec, ref)
    await store.enqueue("j767b")
    await store.grant_slot("j767b")
    await store.update_status(
        "j767b",
        service_status="running",
        has_verdict=False,
        worker_ref=ref,
    )

    await vd.reap_if_orphaned(
        "j767b",
        expected_worker_ref=ref,
        job_exists=False,
        job_active=False,
        store=store,
    )

    after = json.loads((spec / "status.json").read_text())
    assert after["status"] == "triaged", "a reap must never overwrite a verdict"


async def test_reap_without_a_recorded_spec_dir_is_harmless(store):
    """Pre-#767 rows carry no spec_dir; the reap must still mark the row."""
    await store.enqueue("j767c")
    await store.update_status(
        "j767c", worker_ref={"kind": "k8s-job", "job_name": "j767c"}
    )
    await store.grant_slot("j767c")
    rec = await vd.reap_if_orphaned(
        "j767c",
        expected_worker_ref={"kind": "k8s-job", "job_name": "j767c"},
        job_exists=False,
        job_active=False,
        store=store,
    )
    assert rec is not None and rec["lifecycle_state"] == "stuck"


# ── Factory#638: the trace crosses the verify Job boundary ──────────────────── #
#
# The verify Job was the second boundary a trace stopped at. This builder does
# not go through the hub's ``build_job_manifest`` — it wraps ``kube_sandbox`` and
# assembles its own env — so it inherited none of ``trace_env()`` for free.
#
# These assert the DISPATCHER's half only. The Job's half (that the Job opens a
# span whose parent is this traceparent) is tests/test_job_tracing.py, and
# neither half is worth anything alone: env without an emitter is correct-looking
# configuration on a Job that produces nothing, which reads as coverage while the
# trace still stops at the seam.

_DISPATCHER_TP = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
_FAKE_ENDPOINT = "http://observe:5080/api/default"


def _job_env(monkeypatch) -> dict:
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    return {e["name"]: e for e in ps["containers"][0]["env"]}


def test_verify_job_carries_the_dispatchers_traceparent(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", _FAKE_ENDPOINT)
    monkeypatch.setattr(job_dispatch, "current_traceparent", lambda: _DISPATCHER_TP)

    env = _job_env(monkeypatch)

    assert env["TRACEPARENT"]["value"] == _DISPATCHER_TP
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"] == _FAKE_ENDPOINT
    # <service>-job, so the collector can tell a Job's spans from its
    # dispatcher's — and so trace-silence-check's `LIKE '%-job'` join assertion
    # picks them up without job-side names joining EXPECTED_SERVICES.
    assert env["OTEL_SERVICE_NAME"]["value"] == "tfactory-job"


def test_the_collector_credential_crosses_as_a_reference_never_a_value(monkeypatch):
    # observe-otlp-auth-sync rotates this Secret hourly (Factory#606). A literal
    # would both freeze it and write a Basic credential into an object every
    # namespace reader can `kubectl get -o yaml`.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", _FAKE_ENDPOINT)
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Basic NOT-A-REAL-VALUE"
    )

    entry = _job_env(monkeypatch)["OTEL_EXPORTER_OTLP_HEADERS"]

    assert "value" not in entry, entry
    assert entry["valueFrom"]["secretKeyRef"]["name"] == job_dispatch.OTLP_AUTH_SECRET
    # optional: a cluster with no Secret dispatches Jobs that do not export,
    # rather than Jobs stuck in CreateContainerConfigError. A verify that cannot
    # trace must still be able to run.
    assert entry["valueFrom"]["secretKeyRef"]["optional"] is True


def test_no_collector_means_no_trace_env_at_all(monkeypatch):
    # Off-cluster and in every test run there is no collector, and a Job carrying
    # OTLP config pointed at nothing spends its exporter's retry budget for no
    # spans.
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    names = set(_job_env(monkeypatch))

    assert not (
        names & {"TRACEPARENT", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SERVICE_NAME"}
    )


def test_no_active_span_means_no_traceparent(monkeypatch):
    # There is then no trace to join, and an unparented job span is volume with
    # no question attached — it is exactly what trace-silence-check reports as an
    # orphaned job-side span.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", _FAKE_ENDPOINT)
    monkeypatch.setattr(job_dispatch, "current_traceparent", lambda: None)

    env = _job_env(monkeypatch)

    assert "TRACEPARENT" not in env
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"] == _FAKE_ENDPOINT


async def test_a_succeeded_job_does_not_fail_the_spec(store, tmp_path):
    """#1014: a Job that exited 0 handed off — it must not fail the run.

    Observed live: a run was marked `failed` at 18:28:37 because the generate
    Job finished without a verdict row, a successor Job started at 18:28:39, and
    the spec reached `triaged` normally at 18:42. The row is per-Job; the spec
    is per-run, and only a Job that DIED speaks for it.
    """
    spec = _spec_ws(tmp_path, status="generated")
    await store.enqueue("j1014")
    await store.grant_slot("j1014")
    await store.update_status(
        "j1014",
        service_status="running",
        has_verdict=False,
        worker_ref={"kind": "k8s-job", "job_name": "v", "spec_dir": str(spec)},
    )

    rec = await vd.reap_if_orphaned(
        "j1014",
        expected_worker_ref={"kind": "k8s-job", "job_name": "v", "spec_dir": str(spec)},
        job_exists=True,
        job_active=False,
        job_succeeded=True,
        store=store,
    )

    # The row still closes — a successful Job that wrote no verdict row would
    # otherwise strand it forever, which is what #767 was about.
    assert rec is not None and rec["lifecycle_state"] == "stuck"
    # But the spec is untouched, so the successor's run is not declared dead.
    after = json.loads((spec / "status.json").read_text())
    assert after["status"] == "generated", after
    assert "phase" not in after or after["phase"] != "verify_job_reaped", after
    assert "reaped_reason" not in after, after


async def test_a_deadline_killed_job_still_fails_the_spec(store, tmp_path):
    """#767 must keep working: a Job that DIED still reaps its spec.

    The #1014 fix narrows the reaper, so this pins the direction it must not
    narrow — otherwise a genuinely stranded spec sits busy forever again.
    """
    spec = _spec_ws(tmp_path, status="evaluating")
    ref = {
        "kind": "k8s-job",
        "job_name": "v",
        "namespace": "factory",
        "job_id": "j1014b",
        "spec_dir": str(spec),
    }
    vd._record_spec_worker_ref(spec, ref)
    await store.enqueue("j1014b")
    await store.grant_slot("j1014b")
    await store.update_status(
        "j1014b",
        service_status="running",
        has_verdict=False,
        worker_ref=ref,
    )

    rec = await vd.reap_if_orphaned(
        "j1014b",
        expected_worker_ref=ref,
        job_exists=True,
        job_active=False,
        job_succeeded=False,
        store=store,
    )

    assert rec is not None and rec["lifecycle_state"] == "stuck"
    after = json.loads((spec / "status.json").read_text())
    assert after["status"] == "failed", after
    assert after["phase"] == "verify_job_reaped", after
    assert "deadline/backoff" in after["reaped_reason"], after


async def test_probe_reads_succeeded_off_the_real_k8s_status(monkeypatch):
    """The k8s status carries it; the probe used to throw it away.

    Drives the real in-cluster branch (probe_fn=None) rather than an injected
    double — an injected probe cannot catch the probe forgetting to read
    `status.succeeded`, which is the actual defect behind #1014.
    """

    class _Status:
        active = 0
        succeeded = 1

    class _Job:
        status = _Status()

    class _Batch:
        async def read_namespaced_job(self, _name, _ns):
            return _Job()

    class _Api:
        async def close(self):
            return None

    async def _fake_batch():
        return _Api(), _Batch()

    monkeypatch.setattr(vd, "_k8s_batch", _fake_batch)

    exists, active, succeeded = await vd._probe_job("factory", "v")
    assert (exists, active, succeeded) == (True, False, True)


async def test_probe_reports_a_deadline_killed_job_as_not_succeeded(monkeypatch):
    """The other side of the same read: failed Job must not look successful."""

    class _Status:
        active = 0
        succeeded = 0
        conditions = [SimpleNamespace(type="Failed", status="True")]

    class _Job:
        status = _Status()

    class _Batch:
        async def read_namespaced_job(self, _name, _ns):
            return _Job()

    class _Api:
        async def close(self):
            return None

    async def _fake_batch():
        return _Api(), _Batch()

    monkeypatch.setattr(vd, "_k8s_batch", _fake_batch)

    assert await vd._probe_job("factory", "v") == (True, False, False)


async def test_a_legacy_two_tuple_probe_is_read_as_succeeded_unknown():
    """An older probe must not be read as claiming success."""

    async def _legacy(_ns, _name):
        return True, False

    exists, active, succeeded = await vd._probe_job("factory", "v", probe_fn=_legacy)
    assert (exists, active, succeeded) == (True, False, False)


# ── the verify Job could not upload its own evidence (#1152 follow-up) ────────
#
# The verify Job is a SEPARATE pod: it inherits nothing from the control plane.
# S3_* is set on the tfactory Deployment by factory-gitops, not on the Job, so
# verify_artifacts logged "S3_ENDPOINT unset; skipping artifact upload" and
# returned [] -- fail-open by design, so the verdict was right and the
# screenshots, recordings and junit it had just produced were silently dropped.
#
# Observed on spec 160: the browser lane EXECUTED and committed tests, and the
# evidence on the branch stayed byte-identical to main. A lane that runs and
# uploads nothing is indistinguishable from one that never ran.


def _s3_env(monkeypatch, *, secret_name: str | None = None) -> None:
    monkeypatch.setenv("S3_ENDPOINT", "http://minio.factory.svc.cluster.local:9000")
    monkeypatch.setenv("S3_BUCKET", "factory")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("S3_SECRET_KEY", "sk")
    if secret_name:
        monkeypatch.setenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", secret_name)
    else:
        monkeypatch.delenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", raising=False)


def test_the_verify_job_gets_the_object_store_env(monkeypatch) -> None:
    """All four, or the upload no-ops and the evidence is lost."""
    from agents.verify_dispatch import _provider_env_entries

    _s3_env(monkeypatch)
    names = {e["name"] for e in _provider_env_entries() if e["name"].startswith("S3_")}

    assert names == {"S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY"}


def test_the_credentials_use_secretkeyref_when_a_secret_is_configured(
    monkeypatch,
) -> None:
    """Endpoint and bucket are config; the keys are credentials. With an
    env-Secret configured they must be sourced by reference so no literal lands
    in the manifest or in etcd."""
    from agents.verify_dispatch import _provider_env_entries

    _s3_env(monkeypatch, secret_name="factory-secrets")
    by = {e["name"]: e for e in _provider_env_entries() if e["name"].startswith("S3_")}

    assert by["S3_ENDPOINT"]["value"].endswith(":9000")
    assert by["S3_BUCKET"]["value"] == "factory"
    for cred in ("S3_ACCESS_KEY", "S3_SECRET_KEY"):
        ref = by[cred]["valueFrom"]["secretKeyRef"]
        assert ref["name"] == "factory-secrets"
        assert "value" not in by[cred], f"{cred} must not carry a literal"
    assert by["S3_ACCESS_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "s3-access-key"


def test_nothing_is_forwarded_when_the_pod_has_no_object_store(monkeypatch) -> None:
    """Unset stays unset. Upload is an enhancement, never a verdict blocker, so
    a deployment without object storage must dispatch exactly as before."""
    from agents.verify_dispatch import _provider_env_entries

    for var in (
        "S3_ENDPOINT",
        "S3_BUCKET",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "TFACTORY_VERIFY_PROVIDER_SECRET_NAME",
    ):
        monkeypatch.delenv(var, raising=False)

    assert not [e for e in _provider_env_entries() if e["name"].startswith("S3_")]


# ─── #1160: packed dispatch ────────────────────────────────────────────────────


async def _dispatch_packed(tmp_path, store, monkeypatch):
    spec = tmp_path / "spec"
    spec.mkdir()
    uri = "s3://factory-artifacts/tfactory/7/proj:900/workspace/workspace.tar.gz"
    monkeypatch.setattr(vd, "_pack_workspace_for", lambda **_kw: uri)
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="proj:900",
        spec_dir=spec,
        project_dir=spec / ".worktree",
        correlation_key=7,
        sandbox=_FakeSandbox(),
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    return spec, uri, apply.calls[0][1]


async def test_packed_dispatch_records_where_the_workspace_went(
    tmp_path, store, monkeypatch
):
    """The sweep finds packed specs by the URI in the durable worker ref."""
    spec, uri, _manifest = await _dispatch_packed(tmp_path, store, monkeypatch)
    on_disk = json.loads((spec / vd.SPEC_WORKER_REF_FILE).read_text())
    durable = (await store.get("proj:900"))["worker_ref"]
    for ref in (on_disk, durable):
        assert ref["workspace_uri"] == uri
        assert ref["project_dir"] == str(spec / ".worktree")
        assert ref["job_id"] == "proj:900"


async def test_a_rerun_restores_the_newest_attempt_and_sends_its_own_completion(
    tmp_path,
    store,
    monkeypatch,
    fake_s3,
    _fake_workspace_pack,  # noqa: F811 - fixture
):
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_COMPLETION_WEBHOOK", "https://sink.invalid/events")
    monkeypatch.delenv("JOB_ID", raising=False)
    monkeypatch.setattr(vd, "_pack_workspace_for", _fake_workspace_pack)
    sandbox = _FakeSandbox(data_root=str(tmp_path))
    apply = _RecordingApply()
    outbox = tmp_path / "outbox"
    spec_rel = Path("workspaces/project-a/specs/spec-1")
    spec = tmp_path / spec_rel
    worktree = spec / ".worktree"
    worktree.mkdir(parents=True)
    (spec / "context").mkdir()
    (spec / "context" / "source.json").write_text('{"correlation_key": "a#1"}')
    (spec / "status.json").write_text('{"status": "planned"}')
    job_id = gf._verify_job_id(spec)

    async def attempt(number, status):
        result = await vd.dispatch_verify_job(
            job_id=job_id,
            spec_dir=spec,
            project_dir=worktree,
            correlation_key="a#1",
            sandbox=sandbox,
            store=store,
            apply_fn=apply,
        )
        assert result is not None
        # Checked by the caller: what dispatch left of the last attempt's restore.
        left = [
            n
            for n in (vw.RESTORED_SENTINEL, vw._RESTORE_ATTEMPTS)
            if (spec / n).exists()
        ]
        env = {e["name"]: e.get("value") for e in _env_of(apply.calls[-1][1])}
        assert env["TFACTORY_DISPATCH_ID"] == result.worker_ref["dispatch_id"]
        monkeypatch.setenv("TFACTORY_DISPATCH_ID", env["TFACTORY_DISPATCH_ID"])
        root = vw.restore_workspace(
            uri=result.worker_ref["workspace_uri"],
            root=str(tmp_path / f"job-{number}"),
        )
        job_spec = root / spec_rel
        (job_spec / "status.json").write_text(
            json.dumps(
                {
                    "status": status,
                    "updated_at": f"2026-11-28T0{number}:00:00+00:00",
                    "task_id": spec.name,
                    "verdicts_count": 1,
                    "accepted_count": 1,
                }
            )
        )
        vw.mark_pushed_back(job_spec, job_id)
        vw.push_back_workspace(root=root, job_id=job_id, correlation_key="a#1")
        await store.update_status(job_id, service_status=status, has_verdict=True)
        return result.worker_ref, left

    async def sweep():
        return await vd.restore_packed_workspaces_once(
            store, str(tmp_path), publish_completion=True
        )

    def event_id(ref):
        name = f"/tfactory/verify-jobs/{job_id}/{ref['dispatch_id']}"
        return str(uuid5(NAMESPACE_URL, name))

    first, _ = await attempt(1, "triaged")
    assert await sweep() == 1
    queued = [e.id for e in ob.pending(outbox)]
    assert len(queued) == 1
    assert await sweep() == 0
    assert [e.id for e in ob.pending(outbox)] == queued
    (spec / vw._RESTORE_ATTEMPTS).write_text(
        json.dumps({"job_id": job_id, "attempts": 20})
    )

    second, left = await attempt(2, "triager_failed")
    assert left == []

    sent = []

    def refuse(envelope, **_):
        sent.append(envelope["id"])
        raise OSError("outbox volume unavailable")

    with monkeypatch.context() as down:
        down.setattr(vd.completion_outbox, "enqueue", refuse)
        await sweep()
    # #1846: the replaced attempt is dropped before the newer one is queued.
    assert ob.pending(outbox) == []
    (pending,) = (tmp_path / vd._PACKED_COMPLETIONS / spec_rel).glob("*.json")
    assert sent == [json.loads(pending.read_text())["event"]["id"]]

    await sweep()
    assert json.loads((spec / "status.json").read_text())["status"] == "triager_failed"
    assert queued == [event_id(first)]
    assert event_id(first) != event_id(second)
    # #1846: the never-sent older attempt is dropped, so it cannot arrive last.
    assert [e.id for e in ob.pending(outbox)] == [event_id(second)]
    assert sent == [event_id(second)]


async def test_two_projects_with_the_same_slug_keep_both_packed_receipts(
    tmp_path,
    store,
    monkeypatch,
    fake_s3,
    _fake_workspace_pack,  # noqa: F811 - fixture
):
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_COMPLETION_WEBHOOK", "https://sink.invalid/events")
    monkeypatch.delenv("JOB_ID", raising=False)
    monkeypatch.setattr(vd, "_pack_workspace_for", _fake_workspace_pack)
    sandbox = _FakeSandbox(data_root=str(tmp_path))
    apply = _RecordingApply()
    outbox = tmp_path / "outbox"
    events = {}
    jobs = []
    archives = []
    for project in ("project-a", "project-b"):
        spec_rel = Path("workspaces") / project / "specs" / "same-slug"
        spec = tmp_path / spec_rel
        worktree = spec / ".worktree"
        worktree.mkdir(parents=True)
        key = f"{project}#42"
        (spec / "context").mkdir()
        (spec / "context" / "source.json").write_text(
            json.dumps({"correlation_key": key})
        )
        (spec / "status.json").write_text('{"status": "planned"}')
        job_id = gf._verify_job_id(spec)
        result = await vd.dispatch_verify_job(
            job_id=job_id,
            spec_dir=spec,
            project_dir=worktree,
            correlation_key=key,
            sandbox=sandbox,
            store=store,
            apply_fn=apply,
        )
        assert result is not None
        jobs.append((job_id, result.worker_ref))
        uri = result.worker_ref["workspace_uri"]
        archives.append(uri)
        manifest = apply.calls[-1][1]
        env = {entry["name"]: entry.get("value") for entry in _env_of(manifest)}
        assert env["JOB_ID"] == job_id
        assert env["WORKSPACE_URI"] == uri

        job_root = vw.restore_workspace(uri=uri, root=str(tmp_path / f"job-{project}"))
        job_spec = job_root / spec_rel
        (job_spec / "status.json").write_text(
            json.dumps(
                {
                    "status": "triaged",
                    "updated_at": "2026-11-28T08:00:00+00:00",
                    "task_id": spec.name,
                    "verdicts_count": 1,
                    "accepted_count": 1,
                }
            )
        )
        vw.mark_pushed_back(job_spec, job_id)
        assert (
            vw.push_back_workspace(root=job_root, job_id=job_id, correlation_key=key)
            == uri
        )
        await store.update_status(job_id, service_status="triaged", has_verdict=True)
        name = f"/tfactory/verify-jobs/{job_id}/{result.worker_ref['dispatch_id']}"
        events[str(uuid5(NAMESPACE_URL, name))] = key

    assert len({manifest["metadata"]["name"] for _, manifest in apply.calls}) == 2
    assert len({job_id for job_id, _ in jobs}) == len(set(archives)) == len(events) == 2
    for job_id, ref in jobs:
        assert (await store.get(job_id))["worker_ref"] == ref

    def marker_unavailable(*_, **__):
        raise OSError("restore marker unavailable")

    with monkeypatch.context() as blocked:
        blocked.setattr(vw, "_write_sentinel", marker_unavailable)
        assert (
            await vd.restore_packed_workspaces_once(
                store, str(tmp_path), publish_completion=True
            )
            == 0
        )

    assert ob.relay_once(lambda *_: False, root=outbox).failed == 2
    pending = ob.pending(outbox)
    assert {entry.id: entry.envelope["correlation_key"] for entry in pending} == events
    assert all(
        entry.envelope["id"] == entry.id and entry.attempts == 1 for entry in pending
    )
    assert (
        await vd.restore_packed_workspaces_once(
            store, str(tmp_path), publish_completion=True
        )
        == 2
    )
    assert ob.pending(outbox) == pending

    delivered = {}

    def accept(envelope, event_id):
        delivered[event_id] = envelope["correlation_key"]
        return True

    future = datetime.now(UTC) + timedelta(days=1)
    assert ob.relay_once(accept, root=outbox, now=future).delivered == 2
    assert delivered == events


async def test_false_pack_toggle_still_packs(monkeypatch, store, tmp_path):
    monkeypatch.setenv("TFACTORY_PACK_WORKSPACE", "false")
    packed = []

    def _pack(**kwargs):
        packed.append(kwargs["job_id"])
        return "s3://factory-artifacts/test/workspace.tar.gz"

    monkeypatch.setattr(vd, "_pack_workspace_for", _pack)
    spec = tmp_path / "spec"
    spec.mkdir()
    apply = _RecordingApply()
    result = await vd.dispatch_verify_job(
        job_id="toggle-false",
        spec_dir=spec,
        project_dir=spec / ".worktree",
        sandbox=_FakeSandbox(),
        store=store,
        apply_fn=apply,
    )
    assert result is not None
    assert packed == ["toggle-false"]
    assert len(apply.calls) == 1


async def test_reconcile_tick_runs_the_restore_sweep(store, monkeypatch):
    """The sweep is only useful if the 15 s tick actually calls it — with the
    same store and the data root the packs were made against."""
    calls: list[tuple[object, str, bool]] = []

    async def _sweep(s, data_root, *, publish_completion):
        calls.append((s, data_root, publish_completion))
        return 0

    monkeypatch.setattr(vd, "restore_packed_workspaces_once", _sweep)
    await vd.reconcile_and_reap_once(
        store=store,
        probe_fn=await _probe({}),
        data_root="/data",
        publish_completion=True,
    )
    assert calls == [(store, "/data", True)]


# Factory#1959 slice 1: the model-provider credentials a dispatched verify Job
# receives. Removing one is a later gateway slice; adding one needs a decision.
# Update this set deliberately, never to make the test pass.
_PINNED_JOB_PROVIDER_CREDS = frozenset(
    {
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_COMPATIBLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OLLAMA_API_KEY",
    }
)


@pytest.mark.parametrize("secret_name", ["", "tfactory-verify-provider"])
def test_verify_job_provider_credentials_are_pinned(monkeypatch, secret_name):
    # Both paths: resolved values from the pod env, and secretKeyRef.
    for var in (
        *vd._SDK_PASSTHROUGH_ENV,
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.setenv(var, "dummy")
    monkeypatch.delenv("TFACTORY_VERIFY_OAUTH_SECRET_NAME", raising=False)
    monkeypatch.setenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", secret_name)
    env = _env_of(build_verify_job_manifest(_cfg()))
    creds = {
        e["name"]
        for e in env
        if e["name"].endswith(("_API_KEY", "_AUTH_TOKEN", "_OAUTH_TOKEN"))
    }
    assert creds == _PINNED_JOB_PROVIDER_CREDS


# ── Factory#1959 stage 2: the verify Job reaches models through the gateway ───


def _gateway_env(monkeypatch, *, secret_name=None, gateway=True, token="gw-tok"):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-direct")
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "direct-compat")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://ollama.com")
    monkeypatch.setenv("OLLAMA_API_KEY", "oll-direct")
    monkeypatch.setenv("GEMINI_API_KEY", "gem")
    for var, val in (
        (
            "TFACTORY_MODEL_GATEWAY_URL",
            "http://gw.gateway.svc:8080/" if gateway else None,
        ),
        ("TFACTORY_MODEL_GATEWAY_TOKEN", token),
        ("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", secret_name),
    ):
        if val:
            monkeypatch.setenv(var, val)
        else:
            monkeypatch.delenv(var, raising=False)


def _by_name():
    from agents.verify_dispatch import _provider_env_entries

    return {e["name"]: e for e in _provider_env_entries()}


def test_gateway_flag_off_keeps_the_direct_provider_env(monkeypatch) -> None:
    _gateway_env(monkeypatch, gateway=False)
    by = _by_name()
    assert by["OPENAI_COMPATIBLE_BASE_URL"]["value"] == "https://ollama.com"
    assert by["OPENAI_API_KEY"]["value"] == "sk-direct"
    assert by["OLLAMA_API_KEY"]["value"] == "oll-direct"


def test_gateway_flag_replaces_direct_keys_with_the_gateway(monkeypatch) -> None:
    _gateway_env(monkeypatch)
    by = _by_name()
    assert by["OPENAI_API_KEY"]["value"] == "sk-direct"  # Codex keeps its key
    assert "OLLAMA_API_KEY" not in by
    assert by["OPENAI_COMPATIBLE_BASE_URL"]["value"] == "http://gw.gateway.svc:8080"
    assert by["OPENAI_COMPATIBLE_API_KEY"]["value"] == "gw-tok"
    assert by["GEMINI_API_KEY"]["value"] == "gem"  # other planes untouched


def test_gateway_flag_with_secret_never_forwards_a_direct_key(monkeypatch) -> None:
    _gateway_env(monkeypatch, secret_name="factory-secrets")
    by = _by_name()
    assert "OLLAMA_API_KEY" not in by
    ref = by["OPENAI_COMPATIBLE_API_KEY"]["valueFrom"]["secretKeyRef"]
    assert (ref["name"], ref["key"]) == ("factory-secrets", "model-gateway-token")
    assert "value" not in by["OPENAI_COMPATIBLE_API_KEY"]
    assert ref["optional"] is False


def test_gateway_flag_without_a_token_never_falls_back_to_a_direct_key(
    monkeypatch,
) -> None:
    _gateway_env(monkeypatch, token="")
    by = _by_name()
    assert by["OPENAI_COMPATIBLE_API_KEY"]["value"] == "gateway-token-not-configured"
    assert by["OPENAI_COMPATIBLE_BASE_URL"]["value"] == "http://gw.gateway.svc:8080"


def test_run_limits_reach_the_dispatched_job(monkeypatch):
    """#1515: run_guard reads these inside the Job, so the Job env must carry them."""
    for k, v in {
        "TFACTORY_ACT_GUARDRAIL": "off",
        "TFACTORY_RUN_TOKEN_CEILING": "0",
        "TFACTORY_MAX_TURNS": "50",
        "TFACTORY_GUARDRAIL_REPEAT_FAIL": "9",
    }.items():
        monkeypatch.setenv(k, v)
    ps = build_verify_job_manifest(_cfg())["spec"]["template"]["spec"]
    env = {e["name"]: e["value"] for e in ps["containers"][0]["env"]}
    assert env["TFACTORY_ACT_GUARDRAIL"] == "off"
    assert env["TFACTORY_RUN_TOKEN_CEILING"] == "0"
    assert env["TFACTORY_MAX_TURNS"] == "50"
    assert env["TFACTORY_GUARDRAIL_REPEAT_FAIL"] == "9"


@pytest.mark.parametrize("drift", ["none", "durable", "workspace", "missing"])
async def test_orphan_retry_after_stuck(store, tmp_path, monkeypatch, drift):
    spec = _dispatch_spec(tmp_path)
    monkeypatch.setenv(vw.ENV_RESTORE_MAX_ATTEMPTS, "1")
    job_id = "orphan"
    ref = (await _dispatch(store, job_id, spec)).worker_ref
    path = spec / "status.json"
    original = path.read_bytes()
    sends = []
    monkeypatch.setattr(
        "agents.workspace_status._send_completion",
        lambda _, status: sends.append(status),
    )
    write = vd.write_json_atomic

    def unavailable(target, data):
        if target == path:
            raise OSError("workspace unavailable")
        write(target, data)

    with monkeypatch.context() as blocked:
        blocked.setattr(vd, "write_json_atomic", unavailable)
        rec = await vd.reap_if_orphaned(
            job_id,
            expected_worker_ref=ref,
            job_exists=False,
            job_active=False,
            store=store,
            data_root=str(tmp_path),
        )
    assert rec["lifecycle_state"] == "stuck"
    (receipt,) = (tmp_path / vd._ORPHAN_RETRIES).glob("*.json")
    assert json.loads(receipt.read_text())["worker_ref"] == ref
    assert sends == [] and path.read_bytes() == original

    newer = dict(ref, dispatch_id="new")
    if drift == "durable":
        await store.update_status(job_id, worker_ref=newer, service_status="triaged")
    elif drift == "workspace":
        vd._record_spec_worker_ref(spec, newer)
    elif drift == "missing":
        (spec / vd.SPEC_WORKER_REF_FILE).unlink()
    if drift == "none":
        # The restore gives up on the first tick; the mark then still cannot be
        # written, so the receipt is kept for another try.
        await vd.reconcile_and_reap_once(store=store, data_root=str(tmp_path))
        with monkeypatch.context() as blocked:
            blocked.setattr(vd, "write_json_atomic", unavailable)
            await vd.reconcile_and_reap_once(store=store, data_root=str(tmp_path))
        assert receipt.exists() and sends == [] and path.read_bytes() == original
    for _ in range(2):
        await vd.reconcile_and_reap_once(store=store, data_root=str(tmp_path))
    assert receipt.exists() == (drift == "missing")
    if drift == "none":
        assert sends == [json.loads(path.read_text())]
        assert sends[0]["status"] == "failed"
    else:
        assert sends == [] and path.read_bytes() == original


async def test_staging_failure_leaves_orphan_active(store, tmp_path, monkeypatch):
    spec = _dispatch_spec(tmp_path)
    ref = (await _dispatch(store, "orphan", spec)).worker_ref
    (tmp_path / vd._ORPHAN_RETRIES).write_text("read-only mount")
    assert (
        await vd.reap_if_orphaned(
            "orphan",
            expected_worker_ref=ref,
            job_exists=False,
            job_active=False,
            store=store,
            data_root=str(tmp_path),
        )
        is None
    )
    assert (await store.get("orphan"))["lifecycle_state"] == "queued"
    assert json.loads((spec / "status.json").read_text())["status"] == "evaluating"


@pytest.mark.parametrize("drift", ["workspace", "done", "unclaimed_done"])
async def test_pack_failure_refuses_changed_owner_or_finished_row(
    store, tmp_path, monkeypatch, drift
):
    import threading

    spec = _dispatch_spec(tmp_path)
    job_id = "repack"
    if drift == "unclaimed_done":
        await store.enqueue(job_id)
    else:
        ref = (await _dispatch(store, job_id, spec)).worker_ref
    started, release = threading.Event(), threading.Event()

    def failing_pack(**_):
        started.set()
        assert release.wait(5)
        return None

    monkeypatch.setattr(vd, "_pack_workspace_for", failing_pack)
    task = asyncio.create_task(_dispatch(store, job_id, spec))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if drift == "workspace":
            vd._record_spec_worker_ref(spec, dict(ref, dispatch_id="new"))
        else:
            await store.update_status(
                job_id, service_status="triaged", has_verdict=True
            )
        row = await store.get(job_id)
        original = (spec / "status.json").read_bytes()
    finally:
        release.set()
    with pytest.raises(vd.VerifyWorkspacePackError):
        await task
    assert (await store.get(job_id)) == row
    assert (spec / "status.json").read_bytes() == original


@pytest.mark.parametrize("race", ["owner", "deadline"])
async def test_last_workspace_check_precedes_create(store, tmp_path, monkeypatch, race):
    spec = _dispatch_spec(tmp_path, status="evaluated")
    mark = vd._mark_spec_verifying
    clock = [1000.0]
    monkeypatch.setattr(vd, "_wall_time", lambda: clock[0])

    def slow_lock(spec, ref):
        if race == "owner":
            vd._record_spec_worker_ref(spec, dict(ref, dispatch_id="replacement"))
        else:
            clock[0] = ref["create_pending_until"]
        mark(spec, ref)

    monkeypatch.setattr(vd, "_mark_spec_verifying", slow_lock)
    apply = _RecordingApply()
    with pytest.raises(vd.VerifyWorkspacePackError):
        await vd.dispatch_verify_job(
            job_id="late",
            spec_dir=spec,
            project_dir=tmp_path,
            sandbox=_FakeSandbox(),
            store=store,
            apply_fn=apply,
        )
    assert not apply.calls
    assert json.loads((spec / "status.json").read_text())["status"] == "evaluated"


@pytest.mark.parametrize("workspace_status", ["generated", "triaged"])
async def test_pack_failure_after_completed_attempt(
    store, tmp_path, monkeypatch, workspace_status
):
    spec = _dispatch_spec(tmp_path)
    await _dispatch(store, "rerun", spec)
    previous = await store.update_status(
        "rerun", service_status="triaged", has_verdict=True
    )
    path = spec / "status.json"
    path.write_text(json.dumps({"status": workspace_status}))
    sends = []
    monkeypatch.setattr(
        "agents.workspace_status._send_completion",
        lambda _, status: sends.append(status),
    )
    monkeypatch.setattr(vd, "_pack_workspace_for", lambda **_: None)
    with pytest.raises(vd.VerifyWorkspacePackError):
        await _dispatch(store, "rerun", spec)
    row = await store.get("rerun")
    status = json.loads(path.read_text())
    if workspace_status == "generated":
        assert row["lifecycle_state"] == "stuck" and row["result"] is None
        assert status["phase"] == "verify_workspace_pack_failed"
        assert sends == [status]
    else:
        assert row == previous and status == {"status": "triaged"} and not sends


@pytest.mark.parametrize("owner", ["absent", "attempted", "replacement"])
async def test_first_registration_failure_publishes_on_retry(
    store, tmp_path, monkeypatch, owner
):
    spec = _dispatch_spec(tmp_path)
    sends = []
    monkeypatch.setattr(
        "agents.workspace_status._send_completion",
        lambda _, status: sends.append(status),
    )

    def unavailable(*_args, **_kwargs):
        raise OSError("workspace unavailable")

    record = vd._record_spec_worker_ref

    def fail_registration(path, ref, *, expected):
        if owner == "attempted":
            record(path, ref, expected=expected)
        raise OSError("workspace registration unavailable")

    monkeypatch.setattr(vd, "_record_spec_worker_ref", fail_registration)
    with monkeypatch.context() as blocked:
        blocked.setattr(vd, "_mark_spec_reaped", unavailable)
        with pytest.raises(vd.VerifyWorkspacePackError):
            await _dispatch(store, "first", spec)
    row = await store.get("first")
    assert row["lifecycle_state"] == "stuck"
    if owner == "replacement":
        record(spec, dict(row["worker_ref"], dispatch_id="replacement"))
    await vd.reconcile_and_reap_once(store=store, data_root=str(tmp_path))
    status = json.loads((spec / "status.json").read_text())
    if owner == "replacement":
        assert status["status"] == "generated" and not sends
    else:
        assert status["status"] == "failed" and status["reaped_reason"] == row["error"]
        assert sends == [status]


async def test_pack_failure_with_unchanged_workspace_from_other_job(
    store, tmp_path, monkeypatch
):
    spec = _dispatch_spec(tmp_path)
    await _dispatch(store, "old", spec)
    previous = await store.update_status("old", service_status="triaged")
    (spec / "status.json").write_text(json.dumps({"status": "generated"}))
    monkeypatch.setattr(vd, "_pack_workspace_for", lambda **_: None)
    with pytest.raises(vd.VerifyWorkspacePackError):
        await _dispatch(store, "new", spec)
    assert (await store.get("new"))["lifecycle_state"] == "stuck"
    assert await store.get("old") == previous
    assert json.loads((spec / "status.json").read_text())["status"] == "failed"


# ── #1825: the Job gets identity from the control plane only ──────────────


def test_manifest_always_sets_the_identity_variable() -> None:
    env = _env_of(build_verify_job_manifest(_cfg()))
    values = [e["value"] for e in env if e["name"] == "TFACTORY_SOURCE_IDENTITY"]
    assert values == ["null"]


async def test_an_unreadable_identity_record_submits_no_job(store, tmp_path) -> None:
    from agents import source_identity

    spec = tmp_path / "workspaces" / "proj" / "specs" / "046"
    spec.mkdir(parents=True)
    record = source_identity.record_path(spec)
    record.parent.mkdir(parents=True)
    record.write_text("{broken")
    apply = _RecordingApply()

    with pytest.raises(vd.VerifyWorkspacePackError):
        await vd.dispatch_verify_job(
            job_id="proj:046",
            spec_dir=spec,
            project_dir=spec,
            sandbox=_FakeSandbox(namespace="factory"),
            store=store,
            apply_fn=apply,
        )

    assert apply.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("publish", [True, False])
async def test_packed_restore_leaves_one_announcer(
    tmp_path,
    store,
    monkeypatch,
    fake_s3,
    _fake_workspace_pack,  # noqa: F811 - fixture
    publish,
):
    """#1846, #1897: the receipt announces the result, so no owed send does."""
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_COMPLETION_WEBHOOK", "https://sink.invalid/events")
    monkeypatch.delenv("JOB_ID", raising=False)
    monkeypatch.setattr(ob, "_default_deliver", lambda *_: False)  # no network
    monkeypatch.setattr(vd, "_pack_workspace_for", _fake_workspace_pack)
    spec_rel = Path("workspaces/project-a/specs/spec-1")
    spec = tmp_path / spec_rel
    (spec / ".worktree").mkdir(parents=True)
    (spec / "context").mkdir()
    (spec / "context" / "source.json").write_text('{"correlation_key": "a#1"}')
    (spec / "status.json").write_text('{"status": "planned"}')
    job_id = gf._verify_job_id(spec)
    result = await vd.dispatch_verify_job(
        job_id=job_id,
        spec_dir=spec,
        project_dir=spec / ".worktree",
        correlation_key="a#1",
        sandbox=_FakeSandbox(data_root=str(tmp_path)),
        store=store,
        apply_fn=_RecordingApply(),
    )
    monkeypatch.setenv("TFACTORY_DISPATCH_ID", result.worker_ref["dispatch_id"])
    root = vw.restore_workspace(
        uri=result.worker_ref["workspace_uri"], root=str(tmp_path / "job")
    )
    job_spec = root / spec_rel
    (job_spec / "status.json").write_text(
        json.dumps(
            {
                "status": "triaged",
                "updated_at": "2026-11-28T01:00:00+00:00",
                "task_id": spec.name,
                "completion_id": "job-side",
            }
        )
    )
    vw.mark_pushed_back(job_spec, job_id)
    vw.push_back_workspace(root=root, job_id=job_id, correlation_key="a#1")
    await store.update_status(job_id, service_status="triaged", has_verdict=True)

    assert (
        await vd.restore_packed_workspaces_once(
            store, str(tmp_path), publish_completion=publish
        )
        == 1
    )

    restored = json.loads((spec / "status.json").read_text())
    assert "completion_id" not in restored
    assert len(ob.pending(tmp_path / "outbox")) == 1


@pytest.mark.asyncio
async def test_stale_packed_receipt_does_not_follow_a_newer_result(
    tmp_path,
    store,
    monkeypatch,
    fake_s3,
    _fake_workspace_pack,  # noqa: F811 - fixture
):
    """#1846: a receipt retried after a newer result is dropped, not published."""
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    spec = tmp_path / "workspaces" / "project-a" / "specs" / "spec-1"
    spec.mkdir(parents=True)
    ref = {
        "spec_dir": str(spec),
        "job_id": "j1",
        "job_name": "n",
        "namespace": "ns",
    }
    (spec / vd.SPEC_WORKER_REF_FILE).write_text(json.dumps(ref))
    (spec / "status.json").write_text('{"status": "failed", "completion_id": "newer"}')
    ob.enqueue({"id": "newer", "status": "failed"})
    receipt = tmp_path / "receipt.json"
    pending = {
        "job_id": "j1",
        "worker_ref": ref,
        "files": 1,
        "event": {"id": "older", "status": "triaged"},
    }
    receipt.write_text(json.dumps(pending))

    vd._deliver_packed_completion(receipt, spec, pending)

    assert [e.id for e in ob.pending(tmp_path / "outbox")] == ["newer"]
    assert not receipt.exists()


@pytest.mark.asyncio
async def test_packed_receipt_of_a_replaced_worker_is_dropped(
    tmp_path,
    store,
    monkeypatch,
    fake_s3,
    _fake_workspace_pack,  # noqa: F811 - fixture
):
    """#1846: the newer attempt is packed too, so its status has no mark."""
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    spec = tmp_path / "workspaces" / "project-a" / "specs" / "spec-1"
    spec.mkdir(parents=True)
    ref = {
        "spec_dir": str(spec),
        "job_id": "j1",
        "job_name": "n",
        "namespace": "ns",
    }
    (spec / vd.SPEC_WORKER_REF_FILE).write_text(json.dumps({**ref, "job_id": "j2"}))
    (spec / "status.json").write_text('{"status": "failed"}')
    receipt = tmp_path / "receipt.json"
    pending = {
        "job_id": "j1",
        "worker_ref": ref,
        "files": 1,
        "event": {"id": "older", "status": "triaged"},
    }
    receipt.write_text(json.dumps(pending))

    vd._deliver_packed_completion(receipt, spec, pending)

    assert [e.id for e in ob.pending(tmp_path / "outbox")] == []
    assert not receipt.exists()


def test_a_job_gets_the_org_context_setting_only_when_it_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def value() -> list[str]:
        env = _env_of(build_verify_job_manifest(_cfg()))
        return [e["value"] for e in env if e["name"] == "TFACTORY_ORG_CONTEXT"]

    monkeypatch.delenv("TFACTORY_ORG_CONTEXT", raising=False)
    assert value() == []
    monkeypatch.setenv("TFACTORY_ORG_CONTEXT", "true")
    assert value() == ["true"]

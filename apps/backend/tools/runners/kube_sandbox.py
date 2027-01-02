"""Kubernetes Job-per-task sandbox — RFC-0005 Tier A execution substrate.

TFactory pods have no container runtime (k3d), so the hardened DockerRunner lanes
cannot spawn anything in-cluster. This backend launches a task's commands as an
ephemeral **Kubernetes Job** using the `tfactory-runner-nix` image, packing
the project worktree into an emptyDir at `/work`, and running
`nix develop /work#default -c <commands>` there — the toolchain (incl. the
playwright browsers) comes from the per-task flake, not the image.

Ported from AIFactory's proven `core/kube_sandbox.py` (RFC-0005 #68).

`build_job_manifest()` is pure (no cluster / no client) and unit-tested; the
async lifecycle (create -> watch -> logs -> delete) uses `kubernetes_asyncio`.

Pod labels come from the vendored hub canonical (`job_dispatch.task_pod_labels`),
not from literals here — Factory#483. This builder predates the hub module and
restated its rules by hand, which is how the pod-label defect arrived three times
independently across the fleet. The hardening below is still TFactory's own and
deliberately diverges (see POD_SECURITY_CONTEXT); only the rules that must agree
fleet-wide are taken from the shared file.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import re
import shlex
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .job_dispatch import task_pod_labels

logger = logging.getLogger(__name__)

# TFactory's workspaces PVC is mounted here in the backend pod (charts/tfactory
# deployment.yaml); project clones live under workspaces/<name>.
_DEFAULT_DATA_ROOT = "/home/nonroot/.tfactory"

# ── Job-pod hardening (#651, Factory#274 compensating controls) ───────────────
#
# Pod-level: pin the RuntimeDefault seccomp profile (previously unset =
# Unconfined on most CRI defaults). `runAsNonRoot` is deliberately NOT set:
# the nix-runner image (nixos/nix) runs its builds as root by design — the
# co-mounted worktree files are uid 65532 (created by the control plane) and
# the warm-store seed copies the image's root-owned /nix — so forcing nonroot
# would break every nix lane. The root user is preserved; the capability
# add-backs below are what that root user actually needs against the
# uid-mismatched co-mount, everything else is dropped.
POD_SECURITY_CONTEXT: dict[str, Any] = {
    "seccompProfile": {"type": "RuntimeDefault"},
}
# Container-level: no privilege escalation, drop ALL capabilities, then add
# back only what the root nix user needs to work on the uid-65532 co-mount:
#   DAC_OVERRIDE — write the 65532-owned worktree at /work (junit/screenshots)
#   FOWNER       — chmod/utimes on 65532-owned files (git/tar/playwright)
#   CHOWN        — `cp -a` ownership preservation when seeding the warm store
#   SETUID/SETGID/KILL — #623: the image ships `build-users-group = nixbld`
#     (+32 nixbld users), so any LOCAL build makes nix setuid to a build user
#     and reap it. Without these, the moment a derivation cannot be substituted
#     from the binary cache, `nix develop` dies:
#         error: setting uid: Operation not permitted
#         error: cannot kill processes for uid '30001'
#     and the lane reports that downstream as a resolution failure. This is not
#     hypothetical: proven on the factory cluster against this same image with
#     exactly the previous add-back set (AIFactory#840/#841). The warm store
#     masks it — a Job that WINS the RWO mount race finds the closure prebuilt
#     and never builds; one that LOSES the race gets the image's cold /nix,
#     needs a local build, and hits this. That composition is the likeliest
#     explanation for this issue's intermittency: the mount race supplies the
#     "sometimes", these missing caps supply the failure.
# For the nonroot verify-orchestration Job these add-backs are inert (a
# non-root process gets no effective capabilities from them).
CONTAINER_SECURITY_CONTEXT: dict[str, Any] = {
    "allowPrivilegeEscalation": False,
    "privileged": False,
    "capabilities": {
        "drop": ["ALL"],
        "add": ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL"],
    },
}


@dataclass
class JobRunResult:
    ok: bool
    exit_code: int
    output: str

    # RunResultLike conformance (agents/run_result.py, #426): expose the same
    # structural surface as DockerRunResult so the Nix-Job and Docker engines
    # return one shape. The Job collects combined pod logs into `output`, so
    # `stdout` mirrors it and `stderr` is empty (the stream split is not
    # preserved by the kubernetes log API used here).
    @property
    def returncode(self) -> int:
        return self.exit_code

    @property
    def stdout(self) -> str:
        return self.output

    @property
    def stderr(self) -> str:
        return ""


# Seconds to wait before each new try of an API server call (#2086).
_API_WAITS = (1, 2, 4, 8, 15)
_HTTP_CONFLICT = 409
_HTTP_TOO_MANY = 429
_HTTP_SERVER_ERROR = 500


def _api_outage(exc: Exception) -> bool:
    """True when the API server failed or was not reached, not when it refused."""
    import aiohttp  # noqa: PLC0415 - comes with the client below

    status: int | None = getattr(exc, "status", None)
    if status:
        return status == _HTTP_TOO_MANY or status >= _HTTP_SERVER_ERROR
    lost = (
        ConnectionError,
        TimeoutError,
        aiohttp.ClientConnectionError,
        aiohttp.ClientPayloadError,
    )
    return isinstance(exc, lost) and not isinstance(exc, aiohttp.ClientSSLError)


async def _through_outage(call: Callable[[], Awaitable[Any]]) -> Any:
    """``call`` the API server, again after a short outage (#2086)."""
    for wait in _API_WAITS:
        try:
            return await call()
        except Exception as exc:
            if not _api_outage(exc):
                raise
            logger.warning(
                "[kube-sandbox] API server call failed, trying again: %s", exc
            )
        await asyncio.sleep(wait)
    return await call()


async def _create_job(batch: Any, namespace: str, manifest: dict[str, Any]) -> None:
    tries = 0

    async def create() -> None:
        nonlocal tries
        tries += 1
        try:
            await batch.create_namespaced_job(namespace, manifest)
        except Exception as exc:
            # The name is random: an earlier try got through after all.
            if tries == 1 or getattr(exc, "status", None) != _HTTP_CONFLICT:
                raise

    await _through_outage(create)


def _container_state(cs: Any) -> str:
    """One-word state for a (init)container status: waiting/running/terminated."""
    s = getattr(cs, "state", None)
    if s and getattr(s, "waiting", None):
        return f"waiting({s.waiting.reason})"
    if s and getattr(s, "running", None):
        return "running"
    if s and getattr(s, "terminated", None):
        return f"terminated(exit={s.terminated.exit_code},{s.terminated.reason})"
    return "unknown"


def _describe_pod(pod: Any) -> str:
    """A compact phase + per-container state summary for a diagnostic message."""
    st = getattr(pod, "status", None)
    if st is None:
        return "no pod status"
    parts = [f"phase={getattr(st, 'phase', '?')}"]
    if getattr(st, "reason", None):
        parts.append(f"reason={st.reason}")
    for cs in st.init_container_statuses or []:
        parts.append(f"init/{cs.name}={_container_state(cs)}")
    for cs in st.container_statuses or []:
        parts.append(f"{cs.name}={_container_state(cs)}")
    for cond in getattr(st, "conditions", None) or []:
        if cond.type == "PodScheduled" and cond.status == "False":
            parts.append(f"unscheduled({cond.reason})")
        if cond.type == "DisruptionTarget" and cond.status == "True":
            parts.append(f"disrupted({cond.reason})")
    return " ".join(parts)


def _lane_started(pod: Any) -> bool:
    """Whether the pod's work container is running or has run."""
    statuses = getattr(getattr(pod, "status", None), "container_statuses", None)
    return any(
        cs.name == "lane" and _container_state(cs).startswith(("running", "terminated"))
        for cs in statuses or []
    )


# Waiting reasons that block a container; PodInitializing/ContainerCreating are normal.
_BLOCKED = frozenset(
    {
        "ErrImagePull",
        "ImagePullBackOff",
        "InvalidImageName",
        "ErrImageNeverPull",
        "ImageInspectError",
        "RegistryUnavailable",
        "CreateContainerConfigError",
        "CreateContainerError",
    }
)


def _never_started(pod: Any) -> bool:
    """Positive evidence only: Pending, not evicted, unscheduled or blocked."""
    st = pod.status
    if st is None or st.phase != "Pending" or st.reason == "Evicted":
        return False
    conditions = {c.type: c.status for c in st.conditions or []}
    if conditions.get("DisruptionTarget") == "True":
        return False
    statuses = (st.init_container_statuses or []) + (st.container_statuses or [])
    return conditions.get("PodScheduled") == "False" or any(
        getattr(getattr(cs.state, "waiting", None), "reason", None) in _BLOCKED
        for cs in statuses
    )


def _never_ran_result(pod: Any, last: Any) -> JobRunResult | None:
    """The "lane never started" result, or None without evidence for it.

    ``pod`` is the pod now, ``last`` the last one seen.
    """
    if last is None or _lane_started(pod) or not _never_started(last):
        return None
    return JobRunResult(
        False, 1, f"{_NEVER_STARTED}{_describe_pod(last)}\n{_NOT_COLLECTED}"
    )


_TTL_ENV = "TFACTORY_SANDBOX_JOB_TTL"
_TTL_DEFAULT = 180


def _resolve_ttl(explicit: int | None) -> int:
    """Seconds a finished sandbox Job (and its logs) survives.

    Overridable because 180s is tuned for a healthy fleet and is exactly wrong
    when something is broken: TFactory#1152's sandbox Jobs failed with
    BackoffLimitExceeded and were garbage-collected before anyone could read why,
    so three separate investigations had only "stability=error" to go on. The
    default is unchanged, so raising it is a deliberate act while debugging
    rather than a standing cost.

    An unparseable value falls back to the default rather than raising. A bad env
    var should not take the verify lane down -- and it must not silently become
    0 either, which Kubernetes reads as "delete immediately" and would destroy
    the very evidence this exists to keep.
    """
    if explicit is not None:
        return explicit
    raw = os.environ.get(_TTL_ENV, "").strip()
    if not raw:
        return _TTL_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not an integer; using %ds", _TTL_ENV, raw, _TTL_DEFAULT
        )
        return _TTL_DEFAULT
    if value <= 0:
        logger.warning(
            "%s=%d is not positive; using %ds", _TTL_ENV, value, _TTL_DEFAULT
        )
        return _TTL_DEFAULT
    return value


def build_job_manifest(
    name: str,
    image: str,
    commands: list[str],
    *,
    namespace: str = "factory",
    image_pull_secret: str = "ghcr-pull",
    cpus: str = "2",
    # 8Gi, not 4Gi. Spec 190 lost two jest verdicts to:
    #     error: Cannot build '/nix/store/...-python3-3.13.13-env.drv'.
    #            Reason: builder failed due to signal 9 (Killed).
    # Signal 9 with the node at 4% of 251Gi is the Job's OWN cgroup limit, not
    # node exhaustion -- a derivation that missed the binary cache has to build
    # locally, inside 4Gi, alongside the store copies already running.
    #
    # This is a response to an observed OOM, not a measured requirement: 8Gi is
    # the next step up and the node has room. `requests == limits` (below), so
    # each concurrent lane reserves this much -- at the ~3-4 concurrent this
    # cluster sustains that is ~32Gi of 251Gi.
    memory: str = "8Gi",
    ttl_seconds: int | None = None,
    timeout: int = 900,
    workspace_uri: str | None = None,
    workdir: str = "/work",
    network_none: bool = False,
    nix_store_pvc: str | None = None,
    service_account: str | None = None,
    # #1507 / AIFactory#1425: a LIMIT only (request pinned to 0: nodes advertise more
    # allocatable than they have). Mirrors the hub job_dispatch default, which
    # TFactory never calls, so without this no lane Job was bounded.
    ephemeral_storage_limit: str = "4Gi",
    services: Sequence[tuple[str, str | None]] = (),
    # TFactory#1617: (Secret name, key) of a GitHub token handed to nix as
    # access-tokens, so unlocked flake inputs do not hit the anonymous API limit.
    nix_github_secret: tuple[str, str] | None = None,
) -> dict:
    """Pure builder for the per-task Job manifest. No cluster access.

    When ``workspace_uri`` is given (RFC-0017 #190) the Job takes no workspace PVC:
    ``workdir`` is an ``emptyDir`` and the consumer unpacks the packed workspace
    from ``WORKSPACE_URI`` into it at startup. Without it, the Job is toolchain-only.

    CALLER CONTRACT -- ``emptyDir`` dies with the Job. Screenshots, junit and
    coverage written into ``workdir`` are LOST unless the caller pushes them back
    (``ARTIFACTS_URI``). Getting this wrong is silent: the Job goes green and
    the evidence simply is not there.

    When ``nix_store_pvc`` is given (RFC-0016 #197), the whole ``/nix`` tree is
    served from that warm-store PVC so per-task Nix lane Jobs stop cold-fetching
    the toolchain closure every run. ``/nix`` (not just ``/nix/store``) is mounted
    because the store and its sqlite db (``/nix/var/nix/db``) must stay
    consistent. An initContainer seeds the PVC from the image's own ``/nix`` on
    first use (when empty) so the nix binary's own closure survives the overlay.
    Omitted entirely when ``nix_store_pvc`` is None, leaving cold-fetch unchanged.
    """
    command = " && ".join(commands)
    # RFC-0016 (#465): carry explicit cpu/mem *requests* as well as *limits*. The
    # scheduler bin-packs on requests, so without them a fleet of verify Jobs all
    # land on one node and oversubscribe it (the limits alone don't reserve
    # capacity). requests == limits gives each lane a guaranteed reservation that
    # also caps it, so N concurrent verifies schedule across nodes instead of
    # piling up and OOMing.
    container: dict[str, Any] = {
        "name": "lane",
        "image": image,
        # #777: the runner image (535 MB) is already on any warm node — the k8s
        # default of Always for a `:latest`/mutable tag re-pulled it (~11.5s) on
        # EVERY Job. IfNotPresent makes the node cache authoritative; when the
        # image is dispatched by its immutable `:sha-<short>` tag this is also
        # always-correct (a new build gets a new tag, so no staleness).
        "imagePullPolicy": "IfNotPresent",
        "command": ["bash", "-c", command],
        "env": [],
        "resources": {
            "requests": {
                "cpu": cpus,
                "memory": memory,
                # Explicit 0: k8s copies an omitted request from the limit.
                "ephemeral-storage": "0",
            },
            "limits": {
                "cpu": cpus,
                "memory": memory,
                "ephemeral-storage": ephemeral_storage_limit,
            },
        },
        "securityContext": dict(CONTAINER_SECURITY_CONTEXT),
    }
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        # #1625: service-link env (REDIS_PORT=tcp://...) breaks SUTs that read it.
        "enableServiceLinks": False,
        # Verify lanes need no k8s API, so the token is NOT mounted by default.
        # The deploy lane's `kubectl create --dry-run=server` (VAL-2, #603) is the
        # one exception: pass a scoped service_account and it gets that SA's token
        # so kubectl can auth in-cluster. Factory#569: that Role is now `create`
        # ONLY — no get, no list. `create` is the verb dryRun=All authorizes, and
        # it is the ONLY verb the rung exercises, so this token can read nothing
        # in the namespace (it used to be able to get/list every Secret in
        # `factory`, and this Job is the one place generated content executes). A
        # real write is still blocked by deploy_runner.assert_dry_run.
        "automountServiceAccountToken": bool(service_account),
        "imagePullSecrets": [{"name": image_pull_secret}],
        "securityContext": dict(POD_SECURITY_CONTEXT),
        "containers": [container],
    }
    if service_account:
        pod_spec["serviceAccountName"] = service_account
    env = container["env"]
    # Build as the container's root: with build users, any Nix build on the node
    # kills ours, because both use uid 30001 (#2039).
    nix_config = "build-users-group ="
    if nix_github_secret:
        # secretKeyRef keeps the token out of the manifest; $(VAR) is expanded by
        # the kubelet from the entry above it, so the order matters.
        name_, key_ = nix_github_secret
        ref = {"secretKeyRef": {"name": name_, "key": key_}}
        env.append({"name": "TF_NIX_GITHUB_TOKEN", "valueFrom": ref})
        nix_config += "\naccess-tokens = github.com=$(TF_NIX_GITHUB_TOKEN)"
    env.append({"name": "NIX_CONFIG", "value": nix_config})
    volumes: list[dict[str, Any]] = []
    mounts: list[dict[str, Any]] = []
    if workspace_uri:
        # The consumer unpacks WORKSPACE_URI into this writable emptyDir.
        container["workingDir"] = workdir
        mounts.append({"name": "repo", "mountPath": workdir})
        volumes.append({"name": "repo", "emptyDir": {}})
        # This builder sets no container env otherwise, so create the list rather
        # than appending to one that does not exist.
        container.setdefault("env", []).append(
            {"name": "WORKSPACE_URI", "value": workspace_uri}
        )
    if nix_store_pvc:
        mounts.append({"name": "nix-store", "mountPath": "/nix"})
        volumes.append(
            {
                "name": "nix-store",
                "persistentVolumeClaim": {"claimName": nix_store_pvc},
            }
        )
        pod_spec["initContainers"] = [
            {
                "name": "seed-nix-store",
                "image": image,
                "imagePullPolicy": "IfNotPresent",  # #777: reuse the node cache
                "command": [
                    "sh",
                    "-c",
                    "if [ ! -e /warm/store ]; then "
                    "cp -a /nix/. /warm/ && echo 'seeded warm nix store'; "
                    "else echo 'warm nix store already populated'; fi",
                ],
                "volumeMounts": [{"name": "nix-store", "mountPath": "/warm"}],
                "securityContext": dict(CONTAINER_SECURITY_CONTEXT),
            }
        ]
    for service, version in services:
        if service not in ("postgres", "redis"):
            raise ValueError(f"unsupported sidecar service: {service}")
        tag = (
            version
            if version and re.fullmatch(r"[A-Za-z0-9._-]+", version)
            else ("16" if service == "postgres" else "7")
        )
        user = 70 if service == "postgres" else 999
        env_name = f"TFACTORY_SIDECAR_{service.upper()}_IMAGE"
        sidecar: dict[str, Any] = {
            "name": service,
            "image": os.environ.get(env_name) or f"{service}:{tag}-alpine",
            "imagePullPolicy": "IfNotPresent",
            "restartPolicy": "Always",
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": user,
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"]},
            },
            # postgres' default shared_buffers is 128MB: a 128Mi limit would OOM it.
            "resources": {
                "requests": {"cpu": "50m", "memory": "128Mi"},
                "limits": {
                    "cpu": "500m",
                    "memory": "512Mi" if service == "postgres" else "128Mi",
                },
            },
        }
        if service == "postgres":
            sidecar["env"] = [
                {"name": "PGDATA", "value": "/pgdata/data"},
                {"name": "POSTGRES_USER", "value": "app"},
                {"name": "POSTGRES_PASSWORD", "value": "app"},
                {"name": "POSTGRES_DB", "value": "app"},
            ]
            sidecar["args"] = ["-c", "listen_addresses=127.0.0.1"]
            sidecar["volumeMounts"] = [
                {"name": "postgres-data", "mountPath": "/pgdata"}
            ]
            volumes.append({"name": "postgres-data", "emptyDir": {}})
        else:
            sidecar["args"] = [
                "--bind",
                "127.0.0.1",
                "--save",
                "",
                "--appendonly",
                "no",
            ]
        pod_spec.setdefault("initContainers", []).append(sidecar)
    if mounts:
        container["volumeMounts"] = mounts
    if volumes:
        pod_spec["volumes"] = volumes
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"app": "tfactory-sandbox"},
        },
        "spec": {
            "ttlSecondsAfterFinished": _resolve_ttl(ttl_seconds),
            "backoffLimit": 0,
            "activeDeadlineSeconds": timeout,
            "template": {
                # Factory#483: `app: tfactory-sandbox` is unchanged and load-bearing
                # — networkpolicy-jobs.yaml selects exactly that value — but it is
                # now CONSTRUCTED by the shared helper rather than spelled out, so
                # it cannot drift into the service's own name the way the portal-UI
                # builder's did (TFactory#885). The helper also supplies the two
                # factory.io/* labels this builder never had: factory.io/kind=task
                # is the fleet-wide per-task NetworkPolicy selector (#812) and
                # factory.io/service is what makes the `app` rule checkable at all.
                "metadata": {
                    "labels": {
                        **task_pod_labels("tfactory", role="sandbox"),
                        "job-name": name,
                    }
                },
                "spec": pod_spec,
            },
        },
    }


def pvc_subpath(workdir: str | None, data_root: str = _DEFAULT_DATA_ROOT) -> str | None:
    """Data-root-relative path for an absolute ``workdir``, or None if outside."""
    if not workdir:
        return None
    root = data_root.rstrip("/") + "/"
    norm = workdir.rstrip("/")
    if norm == data_root.rstrip("/"):
        return ""
    if not norm.startswith(root):
        return None
    return norm[len(root) :]


_NOT_COLLECTED = "__TF_LANE_NOT_COLLECTED__"
_NEVER_STARTED = "[kube-sandbox] lane never started: "
# First lines only the host writes; see lane_never_ran.
_HOST_PREFIXES = ("[kube-sandbox] lane pack failed: ", _NEVER_STARTED)


def _lane_log(output: str | None) -> str:
    """The test's own log, which must not pass for a host message."""
    output = (output or "").strip()
    return f"[lane log]\n{output}" if output.startswith(_HOST_PREFIXES) else output


def lane_never_started(out: str) -> bool:
    """Whether the lane's container never started."""
    return out.startswith(_NEVER_STARTED) and lane_not_collected(out)


def lane_not_collected(out: str) -> bool:
    """Whether the sandbox's marker is the last line, as a whole line.

    Only there: a test can print the same text, and must not hide a failure.
    """
    return out.rstrip().splitlines()[-1:] == [_NOT_COLLECTED]


def lane_never_ran(out: str) -> bool:
    """Whether nothing ran: pack or input fetch failed, or the pod never started."""
    if not lane_not_collected(out):
        return False
    if out.startswith(_HOST_PREFIXES):
        return True
    # The fetch failure ends the Job, so only the collection notice follows it.
    job = out.rpartition("\n[kube-sandbox] lane results not collected: ")[0] or out
    return job.rstrip().splitlines()[-2:] == [
        "[kube-sandbox] lane input fetch failed",
        _NOT_COLLECTED,
    ]


def _collected(
    cleanup: Callable[[], None] | None, succeeded: bool, output: str
) -> JobRunResult:
    """Bring a packed lane's results back before grading it (#1391)."""
    if cleanup:
        try:
            cleanup()
        except Exception as exc:  # noqa: BLE001 - never grade missing evidence
            output = re.sub(
                r"^__[A-Z0-9_]+=", r"[not collected] \g<0>", output, flags=re.MULTILINE
            )
            output = (
                f"{output}\n[kube-sandbox] lane results not collected: {exc}"
                "\n__TF_LANE_NOT_COLLECTED__"
            )
            return JobRunResult(False, 1, output.strip())
    return JobRunResult(succeeded, 0 if succeeded else 1, output)


def _presign_client(store: Any) -> object:
    """SigV4 presigner for the lane URLs (#1396).

    botocore presigns SigV2 by default, and MinIO 403s that PUT when it carries
    x-amz-tagging. Built here because artifact_store.py is vendored from the hub.
    """
    import boto3  # type: ignore[import-untyped]  # noqa: PLC0415 - packed path only
    from botocore.config import Config  # type: ignore[import-untyped]  # noqa: PLC0415

    c = store.config
    return boto3.client(
        "s3",
        endpoint_url=c.endpoint,
        aws_access_key_id=c.access_key,
        aws_secret_access_key=c.secret_key,
        region_name=c.region,
        config=Config(signature_version="s3v4"),
    )


class KubeJobSandbox:
    def __init__(
        self,
        image: str,
        *,
        namespace: str = "factory",
        data_root: str = _DEFAULT_DATA_ROOT,
        **manifest_kw,
    ):
        self.image = image
        self.namespace = namespace
        self.data_root = data_root
        self.manifest_kw = manifest_kw

    def with_manifest_kw(self, **overrides: object) -> KubeJobSandbox:
        """A shallow copy with extra build_job_manifest kwargs merged in — used by
        the deploy lane to give ONE Job a service_account + API network for the
        kubectl server-dry-run (#603) without mutating the shared sandbox."""
        clone = KubeJobSandbox(
            self.image,
            namespace=self.namespace,
            data_root=self.data_root,
            **{**self.manifest_kw, **overrides},
        )
        return clone

    def _pack_lane(
        self, name: str, commands: list[str], workdir: str, timeout: int
    ) -> tuple[
        list[str], str, list[dict[str, str]], Callable[[], None], Callable[[], None]
    ]:
        from tools.runners.artifact_store import (  # noqa: PLC0415 - packed path only
            ArtifactRef,
            ArtifactStore,
            StoreConfig,
            pack_workspace,
            parse_uri,
        )

        cfg = StoreConfig.from_env()
        if not cfg.endpoint:
            raise RuntimeError("S3_ENDPOINT is not set for packed lane")
        store = ArtifactStore(cfg)
        uri = pack_workspace(
            store,
            ArtifactRef("tfactory", name, "workspace", bucket=cfg.bucket),
            workdir,
        )
        bucket, in_key = parse_uri(uri)
        out_ref = ArtifactRef(
            "tfactory",
            f"{name}-out",
            "workspace",
            path="workspace.tar.gz",
            bucket=bucket,
        )
        out_uri = out_ref.uri()
        try:
            client = store._client()
            presigner = _presign_client(store)
            in_url = presigner.generate_presigned_url(  # type: ignore[attr-defined]
                "get_object",
                Params={"Bucket": bucket, "Key": in_key},
                ExpiresIn=timeout + 600,
            )
            out_url = presigner.generate_presigned_url(  # type: ignore[attr-defined]
                "put_object",
                Params={
                    "Bucket": bucket,
                    "Key": out_ref.key(),
                    "Tagging": "role=workspace",
                },
                ExpiresIn=timeout + 600,
            )
            extra_env = [
                {"name": "TF_LANE_IN_URL", "value": in_url},
                {"name": "TF_LANE_OUT_URL", "value": out_url},
            ]
        except Exception:
            with contextlib.suppress(Exception):  # best-effort cleanup
                store._client().delete_object(Bucket=bucket, Key=in_key)  # type: ignore[attr-defined]
            raise
        # Push back even when the lane command fails, or its evidence dies with emptyDir.
        # #1393: the push-back shares activeDeadlineSeconds, so the lane gets less.
        reserve = min(120, timeout // 4)
        budget = max(1, timeout - reserve)
        lane_command = shlex.quote(f"( {' && '.join(commands)} )")
        tagging_header = (
            "-H 'x-amz-tagging: role=workspace' "
            if "x-amz-tagging=" not in out_url.lower()
            else ""
        )
        # 2>&1: the pod log does not order two pipes, and the marker must be last.
        wrapped = (
            'set -e; set -o pipefail; { curl -fsS "$TF_LANE_IN_URL" | tar -xz -C /work; } '
            "2>&1 || { echo '[kube-sandbox] lane input fetch failed'; "
            "echo __TF_LANE_NOT_COLLECTED__; exit 1; }; set +o pipefail; "
            f"set +e; timeout -k 10 {budget} bash -c {lane_command}; rc=$?; "
            "find /work -type l -lname '/*' -delete; "
            "tar -czf /tmp/tf_lane_out.tgz -C /work . && "
            f'curl -fsS {tagging_header}-T /tmp/tf_lane_out.tgz "$TF_LANE_OUT_URL" || '
            "echo '[kube-sandbox] lane push-back failed'; exit $rc"
        )

        def collect() -> None:
            self._collect_lane(workdir, out_uri)

        def discard() -> None:
            for key in (in_key, out_ref.key()):
                with contextlib.suppress(Exception):  # cleanup is best effort
                    client.delete_object(Bucket=bucket, Key=key)  # type: ignore[attr-defined]

        return [wrapped], uri, extra_env, collect, discard

    def _collect_lane(self, workdir: str, out_uri: str) -> None:
        from tools.runners.artifact_store import (  # noqa: PLC0415 - packed path only
            ArtifactStore,
            unpack_workspace,
        )

        store = ArtifactStore()
        unpack_workspace(store, out_uri, workdir)

    async def _run_async(
        self, commands: list[str], timeout: int, workdir: str | None
    ) -> JobRunResult:
        name = "tfsbx-" + uuid.uuid4().hex[:10]
        workspace_uri: str | None = None
        extra_env: list[dict[str, str]] = []
        collect: Callable[[], None] | None = None
        discard: Callable[[], None] | None = None
        if workdir:
            try:
                commands, workspace_uri, extra_env, collect, discard = self._pack_lane(
                    name, commands, workdir, timeout
                )
            except Exception as exc:  # noqa: BLE001 - fail before creating a Job
                return JobRunResult(
                    False,
                    1,
                    f"[kube-sandbox] lane pack failed: {exc}\n__TF_LANE_NOT_COLLECTED__",
                )
        try:
            return await self._run_job(
                name, commands, timeout, workspace_uri, extra_env, collect
            )
        finally:
            # #1393: a raise from create/poll must not leak the lane archives.
            if discard:
                discard()

    async def _run_job(  # noqa: PLR0913 - the packed-lane state threaded through
        self,
        name: str,
        commands: list[str],
        deadline_s: int,
        workspace_uri: str | None,
        extra_env: list[dict[str, str]],
        collect: Callable[[], None] | None,
    ) -> JobRunResult:
        from kubernetes_asyncio import client, config

        try:
            config.load_incluster_config()
        except Exception:  # noqa: BLE001 - dev/test fallback
            await config.load_kube_config()

        manifest = build_job_manifest(
            name,
            self.image,
            commands,
            namespace=self.namespace,
            timeout=deadline_s,
            workspace_uri=workspace_uri,
            **self.manifest_kw,
        )
        if extra_env:
            manifest["spec"]["template"]["spec"]["containers"][0].setdefault(
                "env", []
            ).extend(extra_env)
        api = client.ApiClient()
        batch, core = client.BatchV1Api(api), client.CoreV1Api(api)

        async def lane_pod() -> Any:
            pods = await _through_outage(
                lambda: core.list_namespaced_pod(
                    self.namespace, label_selector=f"job-name={name}"
                )
            )
            return pods.items[0] if pods.items else None

        try:
            await _create_job(batch, self.namespace, manifest)
            succeeded = False
            terminal = False
            # The Job deadline deletes a pending pod, so remember what we saw.
            seen: Any = None
            started = False
            for _ in range(max(1, deadline_s // 3)):
                st = (
                    await _through_outage(
                        lambda: batch.read_namespaced_job(name, self.namespace)
                    )
                ).status
                if st and st.succeeded:
                    succeeded = terminal = True
                    break
                if st and st.failed:
                    terminal = True
                    break
                if not started:
                    seen = await lane_pod() or seen
                    started = _lane_started(seen)
                await asyncio.sleep(3)
            pod = await lane_pod()
            last = pod or seen
            if not (succeeded or started) and (never := _never_ran_result(pod, last)):
                return never
            output = ""
            if pod is not None:
                try:
                    # Read the work container explicitly — the pod also has a
                    # seed-nix-store initContainer, and the default target can be
                    # the wrong / not-yet-started container on a slow Nix build.
                    output = await _through_outage(
                        lambda: core.read_namespaced_pod_log(
                            pod.metadata.name, self.namespace, container="lane"
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    output = f"(log unavailable: {exc})"
            output = _lane_log(output)
            # Never return a silent empty log (#621): a build that outran the wait
            # budget, or a lane container still starting, must surface as an env
            # diagnostic so the caller marks the lane errored rather than grading a
            # passing test as a failure.
            if not terminal or not output:
                note = (
                    "job did not reach a terminal state within the wait budget"
                    if not terminal
                    else "empty lane log"
                )
                diag = _describe_pod(last) if last else "no pod created"
                output = f"{output}\n[kube-sandbox] {note}; {diag}".strip()
            return _collected(collect, succeeded, output)
        finally:
            try:
                await batch.delete_namespaced_job(
                    name, self.namespace, propagation_policy="Background"
                )
            except Exception:  # noqa: BLE001 - ttlSecondsAfterFinished GCs anyway
                pass
            await api.close()

    def run(
        self, commands: list[str], *, workdir: str | None = None, timeout: int = 900
    ) -> JobRunResult:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No running loop — the simple synchronous case.
            return asyncio.run(self._run_async(commands, timeout, workdir))
        # Called from WITHIN a running event loop (the async verify evaluator runs
        # this Nix lane). ``asyncio.run()`` would raise "cannot be called from a
        # running event loop", which the caller swallows into a silent host
        # fallback — so the Nix lane never dispatched in the kubejob path. Run the
        # coroutine to completion on a dedicated thread with its own loop.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                lambda: asyncio.run(self._run_async(commands, timeout, workdir))
            ).result()

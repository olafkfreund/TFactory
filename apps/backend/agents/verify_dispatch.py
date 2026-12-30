"""RFC-0016 Phase 2 — dispatch the verify orchestration as a k8s Job (TFactory #466).

Env-gated control/execution split for the verify pipeline. Today the control
plane runs the evaluate→triage pipeline **in-pod** (``run_evaluator`` /
``run_triager`` as background tasks). This module adds an **opt-in** path that
instead dispatches a single Kubernetes Job per spec that runs the whole verify
(``python -m agents.verify_pipeline``) on the **TFactory runtime image** (which
ships the ``agents`` backend package — the thin nix-runner image does NOT, and
running the orchestration there died ``ModuleNotFoundError: No module named
'agents'``, TFactory #466), so the control plane stays thin and verifies scale
across nodes + survive a control-plane roll. The orchestration Job itself does
not need nix; the per-lane test Jobs it dispatches still run on the nix-runner
image and get the SUT toolchain from ``nix develop`` (mirrors AIFactory #686).

Default is OFF: ``verify_exec_mode()`` returns ``inpod`` unless
``TFACTORY_VERIFY_EXEC=kubejob``. When kubejob is selected but the sandbox isn't
configured (no ``TFACTORY_NIX_RUNNER_IMAGE``), callers fall back to in-pod — the
split never hard-fails a verify on a config gap.

Reused seams (no new infra):
  - ``tools.runners.kube_sandbox`` — the proven apply/watch/log/delete lifecycle
    and the pure ``build_job_manifest`` (nix-base image, warm ``/nix`` store PVC,
    packed workspace, ``automountServiceAccountToken: false``, ttl + deadline).
  - ``agents.nix_env.nix_runner_from_env`` — builds the sandbox from the
    deployment's ``TFACTORY_*`` env (image, warm-store PVC, namespace).
  - The durable Postgres ``job-state`` row (#465/#468) — the Job writes its own
    terminal row; the control plane **reconciles by polling Postgres** so a
    missed completion event never strands a job (concurrency-conventions.md §3).
  - The shared job-dispatch contract (hub ``scripts/job_dispatch.py``, vendored
    byte-exact at ``tools/runners/job_dispatch.py``): Job naming
    ``factory-<service>-<job_id_short>``, the DNS-1123 shortener, the shell
    quoter, and the reconcile-by-poll + terminal-state semantics are IMPORTED
    from it (Factory#483). They used to be restated here under a comment naming
    that file, which is a fork with a citation — nothing compared the copy to
    its source, and the pod-label rule from the same contract went on to break
    three services independently. This module still builds its own manifest (it
    wraps kube_sandbox, seeds credentials and forwards provider env, none of
    which the hub builder models); only the rules that must agree fleet-wide
    come from the shared file.

Reaper: ``reap_if_orphaned`` marks a vanished / deadline-exceeded Job ``stuck``
in the durable store so a no-verdict verify surfaces instead of stranding (#464).

Credential SCOPE (TFactory #466 env round-4): the verify Job inherits the LLM
provider credentials the in-pod control plane reads from **environment** —
``CLAUDE_CODE_OAUTH_TOKEN`` plus the non-Claude provider env the evaluator routes
to (OpenAI / OpenAI-compatible / Gemini / Google / Ollama-cloud / GitHub Models).
After this change the in-Job verify works for any model whose provider authenticates
via **env** (the common case). It does NOT yet seed CLI **credential FILES**
(``~/.codex/auth.json``, ``~/.gemini/oauth_creds.json``, copilot ``apps.json``,
or a file-mounted ``~/.claude/.credentials.json``) into the Job pod; providers
that authenticate only via those files (file-only Codex/Copilot/Gemini-OAuth) are
deferred to a follow-up that adds a credential-seeding initContainer to the Job
pod spec. This repo's chart does not currently define such a seed/cli-creds path
for the control-plane pod either, so the env set is the credential surface that
exists here today.

This module is I/O-light and unit-tested with a mocked sandbox + store; no test
needs a real cluster or Postgres.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import time as _wall_time
from types import EllipsisType
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from agents import completion_outbox, source_identity
from agents.workspace_status import (
    TERMINAL_STATUSES,
    truthy,
    worker_ref_lock,
    write_status_patch,
)
from core.file_utils import write_json_atomic
from tools.runners import job_dispatch

_log = logging.getLogger(__name__)

# ── Dispatch/reconcile contract (hub apis/concurrency-conventions.md §3) ──────
#
# Factory#483: these are RE-EXPORTED from the vendored hub canonical, not
# restated. Every name below used to be a hand-copy sitting under a comment that
# named its source, which is precisely what nothing can check: a drift gate needs
# a vendored file to compare, and there was none. The gate now has one.
SERVICE = "tfactory"
KIND = "verify"
JOB_NAME_PREFIX = job_dispatch.JOB_NAME_PREFIX
_DNS_LABEL_MAX = job_dispatch._DNS_LABEL_MAX
# Canonical terminal lifecycle states a reconciler treats as done with the row.
TERMINAL_STATES = job_dispatch.TERMINAL_STATES
# The control plane reconciles by polling the durable job-state table, so a
# missed completion event never strands a job; reporting is idempotent.
RECONCILE_BY = job_dispatch.RECONCILE_BY

_INPOD = "inpod"
_KUBEJOB = "kubejob"
_ATTEMPT_ANNOTATION = "factory.io/verify-attempt"
_CREATE_REQUEST_SECONDS = 30
_CREATE_GRACE_SECONDS = 60
_REPLACE_POLL_SECONDS = 1.0
_REPLACE_MARGIN_SECONDS = 5  # of the create limit, kept for the second create

# Verify orchestration entrypoint the Job runs (see agents/verify_pipeline.py).
_VERIFY_MODULE = "agents.verify_pipeline"

# ── Verify-orchestration Job image + backend path (TFactory #466, mirrors #686) ─
#
# The orchestration Job runs ``python -m agents.verify_pipeline`` — the TFactory
# *backend*, not the SUT. It therefore needs an image that SHIPS the ``agents``
# package, i.e. the TFactory runtime image — NOT the thin nix-runner image
# (TFACTORY_NIX_RUNNER_IMAGE), which only carries the per-task SUT toolchain and
# has no ``agents``. Running the orchestration on the nix runner died with
# ``ModuleNotFoundError: No module named 'agents'``.
#
# The orchestration Job does NOT itself need nix: it only imports + runs the
# pipeline; the per-LANE test Jobs it dispatches (run_evaluator →
# run_pytest_lane_via_nix → kube_sandbox) still run on the nix runner image and
# get the SUT toolchain from ``nix develop`` there. So the verify Job is a plain
# ``python -m agents.verify_pipeline`` on the TFactory image, no outer nix
# develop — exactly the AIFactory #686/#671 "run the service's own image" fix.
#
# Image resolution precedence (first non-empty wins), mirroring AIFactory's
# ``_resolve_build_image``:
#   1. TFACTORY_VERIFY_IMAGE  — explicit operator override for the verify Job ONLY.
#   2. TFACTORY_IMAGE         — the running Deployment's own image ref, injected by
#                               the chart (the pod can't read its own image from
#                               the downward API, so flat-manifest gitops pins it).
#                               Guaranteed to ship the agents package + python.
#   3. the thin nix-runner image — last-resort fallback (logged WARNING): keeps
#                               the manifest buildable in dev/test where neither
#                               var is set, but it CANNOT import agents.
#
# TFACTORY_NIX_RUNNER_IMAGE is deliberately NOT repointed: the per-lane test Jobs
# still need the thin SUT-toolchain image.
_ENV_VERIFY_IMAGE = "TFACTORY_VERIFY_IMAGE"
_ENV_RUNNING_IMAGE = "TFACTORY_IMAGE"
# Where the TFactory backend (the ``agents`` package) lives inside the runtime
# image. Set on PYTHONPATH so ``python -m agents.verify_pipeline`` imports. The
# image bakes this layout (Dockerfile ENV APP_BACKEND_PATH); gitops can override.
_ENV_BACKEND_PATH = "APP_BACKEND_PATH"
_DEFAULT_BACKEND_PATH = "/home/projects/MagesticAI/apps/backend"
# Where the workspaces PVC is mounted on the control plane (kube_sandbox's own
# default). Used when the injected sandbox carries no data_root of its own.
_DEFAULT_DATA_ROOT = "/home/nonroot/.tfactory"
# The verify pipeline's terminal store write imports ``server.*`` (the web-server
# sibling app), so its dir goes on PYTHONPATH too. It sits next to the backend
# (``…/apps/web-server``), derived from the backend path's parent.
_WEB_SERVER_DIRNAME = "web-server"

# ── LLM credential for the verify orchestration Job (TFactory #466, env round-4) ─
#
# The verify pipeline runs the evaluator/test-gen, which calls
# ``agents.evaluator → create_client → core.auth.require_auth_token``. The Job
# env (round-3) carried only JOB_ID/FACTORY_SERVICE/DATABASE_URL/PYTHONPATH, so
# the evaluator died ``ValueError: No OAuth token found`` and the Job ended
# terminal Failed with no verdict — the SAME class of defect as the AIFactory
# build Job. The fix injects the Claude Code OAuth token into the Job container
# ``env`` (NEVER argv — see also the separate PAT-in-argv issue #477), so the
# orchestration resolves the same credential the in-pod control plane uses.
#
# Two injection modes, preferred first:
#   1. secretKeyRef — when ``TFACTORY_VERIFY_OAUTH_SECRET_NAME`` (+ optional
#      ``TFACTORY_VERIFY_OAUTH_SECRET_KEY``, default ``oauth-token``) is set, the
#      env is sourced ``valueFrom.secretKeyRef`` so the literal token never lands
#      in the manifest / etcd / Job spec — k8s injects it at pod start. This is
#      the recommended production path: the operator creates one Secret with a
#      flat ``oauth-token`` key and rotates it independently.
#   2. resolved value — otherwise the token is resolved at dispatch time via
#      ``core.auth.get_auth_token`` (env → TFactory profiles → ~/.claude
#      credentials file → keychain, the exact in-pod resolution order) and set as
#      a literal ``env`` value. Still NOT argv; mirrors how the in-pod path reads
#      its own credential. Used in dev / single-replica deploys that mount the
#      credentials file but have no flat-key Secret.
#
# The evaluator routes by model (agents/evaluator._make_evaluator_client →
# infer_provider_from_model): Claude uses create_client (Claude OAuth above);
# non-Claude models (openai / openai-compatible / gemini / ollama-cloud / github
# models) resolve their OWN provider credentials from env in phase_config +
# providers/. So a verify routed to a non-Claude model needs that provider's env
# too — Claude-only injection would green the default verify but break any
# non-Claude one. We therefore forward the FULL provider/runtime env the in-pod
# control plane reads (each only when set on the pod), as container ``env`` —
# secretKeyRef for secrets when an env-source Secret is configured, else a
# resolved value (never argv, cf. #477). ``ANTHROPIC_API_KEY`` is deliberately
# excluded (core.auth never falls back to it — forwarding would risk silent API
# billing). CLI-FILE creds (~/.codex/auth.json, ~/.gemini/oauth_creds.json,
# copilot apps.json) are NOT seeded into the Job here — see the SCOPE note below.
# These are env-var / Secret-KEY NAMES, not credentials (S105 false positives).
_OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 - env var name, not a secret
_ENV_OAUTH_SECRET_NAME = "TFACTORY_VERIFY_OAUTH_SECRET_NAME"  # noqa: S105 - env var name
_ENV_OAUTH_SECRET_KEY = "TFACTORY_VERIFY_OAUTH_SECRET_KEY"  # noqa: S105 - env var name
_DEFAULT_OAUTH_SECRET_KEY = "oauth-token"  # noqa: S105 - default Secret key name
# Provider/runtime env forwarded to the verify Job when set on the pod. Two sets:
# the Claude SDK custom-endpoint/model/runtime knobs (mirrors core.auth.
# SDK_ENV_VARS) AND the non-Claude provider keys/base-urls the evaluator reads
# from env (verified against phase_config.py + providers/ in this repo). Secrets
# (API keys/tokens) and config (base URLs/model defaults) are forwarded the same
# way — value when resolved on the pod, or secretKeyRef when an env-Secret is
# configured (see _provider_env_entries). ANTHROPIC_API_KEY is intentionally
# absent (no silent API billing). QA_LLM_PROVIDER is also forwarded so the Job
# infers the same provider as the control plane when set.
_SDK_PASSTHROUGH_ENV: tuple[str, ...] = (
    # Claude SDK custom endpoint + model overrides + runtime knobs.
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "NO_PROXY",
    "DISABLE_TELEMETRY",
    "DISABLE_COST_WARNINGS",
    "API_TIMEOUT_MS",
    # Non-Claude provider credentials + config the evaluator resolves from env
    # (phase_config.py / providers/*). Forwarded only when present on the pod.
    "OPENAI_API_KEY",
    "OPENAI_COMPATIBLE_API_KEY",
    "OPENAI_COMPATIBLE_BASE_URL",
    "OPENAI_COMPATIBLE_REASONING_EFFORT",
    "OPENAI_COMPATIBLE_MAX_TOKENS",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    # Object storage for verify evidence (#1152 follow-up). The verify Job is a
    # SEPARATE pod: it inherits nothing from the control plane, and these four are
    # set on the tfactory Deployment by factory-gitops, not on the Job. Without
    # them verify_artifacts logs "S3_ENDPOINT unset; skipping artifact upload"
    # and returns [] -- fail-open by design, so the verdict is correct and the
    # screenshots, recordings and junit it just produced are silently dropped.
    #
    # Observed on spec 160: the browser lane EXECUTED and committed tests, and
    # the evidence on the branch stayed byte-identical to main. A lane that runs
    # and uploads nothing is indistinguishable from one that never ran, which is
    # the same class of confusion #1161 fixed for lane_progress.
    "S3_ENDPOINT",
    "S3_BUCKET",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    # #871 — the gemini/antigravity CLI refuses to run in an "untrusted"
    # workspace and exits BEFORE any API call. providers/gemini_agentic.py spawns
    # that CLI as a subprocess, which inherits the Job container's env, so the
    # key alone is not enough: without this the Gemini verify leg stalls with no
    # request ever leaving the pod. Same fix AIFactory made on 2026-06-13.
    "GEMINI_CLI_TRUST_WORKSPACE",
    "OLLAMA_API_KEY",
    "OLLAMA_BASE_URL",  # #870 — self-hosted ollama address; without it the Job
    # falls back to the provider's http://localhost:11434 default, where nothing
    # listens inside the Job pod.
    "OLLAMA_CLOUD_BASE_URL",
    "GITHUB_TOKEN",
    # #1953: the merge request comment; only a GitLab task, with posting on.
    "GITLAB_TOKEN",
    "GITLAB_INSTANCE_URL",
    "GITHUB_MODELS_DEFAULT",
    "QA_LLM_PROVIDER",
    # #1649 — CI-native lane opt-in and poll timeout; not secrets.
    "TFACTORY_CI_NATIVE_LANE",
    "TFACTORY_CI_NATIVE_TIMEOUT_S",
    # #1896: sessions in the Job build the org context pack themselves.
    "TFACTORY_ORG_CONTEXT",
    # #1909: evaluator and triager settings read in the Job. A new documented one
    # belongs here or in tests/test_verify_job_settings.py with the reason.
    "TFACTORY_BACKSTAGE_COMPONENT",
    "TFACTORY_BACKSTAGE_TECHINSIGHTS_URL",
    "TFACTORY_BACKSTAGE_TOKEN",
    "TFACTORY_CI_PARITY",
    "TFACTORY_COMPLETION_SENTINEL",
    "TFACTORY_CONTAINER_BIN",
    "TFACTORY_DEP_AGE_CHECK",
    "TFACTORY_EGRESS_ENABLED",
    "TFACTORY_EQUIVALENCE_BACKEND",
    "TFACTORY_EQUIVALENCE_IMAGE",
    "TFACTORY_EQUIVALENCE_LANE",
    "TFACTORY_EVENT_SOURCE",
    "TFACTORY_GEN_SESSION_TIMEOUT_S",
    "TFACTORY_NIX_JOB_CONCURRENCY",
    "TFACTORY_RED_PROOF",
    "TFACTORY_RUNNER_MODE",
    "TFACTORY_STAGE_EVENT_SENTINEL",
    "TFACTORY_STAGE_EVENT_WEBHOOK",
    "TFACTORY_STAGE_EVENT_WEBHOOK_TIMEOUT",
    "TFACTORY_TRIAGER_HARVEST",
    "TFACTORY_VERDICT_VOTES",
    "TFACTORY_VERIFY_BACKEND",
)
# Of the forwarded set, these are SECRETS (API keys / tokens). When an env-Secret
# is configured (_ENV_PROVIDER_SECRET_NAME) they are sourced via secretKeyRef so
# the literal never lands in the manifest; the rest (base URLs / model defaults /
# provider name) are non-secret config forwarded as plain values regardless.
_PROVIDER_SECRET_ENV: frozenset[str] = frozenset(
    {
        # Object-storage credentials. Not a "provider" in the LLM sense, but they
        # want exactly this handling: secretKeyRef when an env-Secret is
        # configured, resolved env value otherwise, and NEVER argv.
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_COMPATIBLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OLLAMA_API_KEY",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        # #1909: a webhook URL may carry its own secret.
        "TFACTORY_BACKSTAGE_TOKEN",
        "TFACTORY_STAGE_EVENT_WEBHOOK",
    }
)
# Never a plain value in the manifest: without a provider Secret they are left out.
_SECRET_REF_ONLY_ENV = frozenset(
    {"TFACTORY_BACKSTAGE_TOKEN", "TFACTORY_STAGE_EVENT_WEBHOOK"}
)
# Optional env-source Secret for the provider secrets above. When set, each secret
# env is sourced ``valueFrom.secretKeyRef`` (name = this value, key = the lower-
# kebab of the env var, e.g. OPENAI_API_KEY -> openai-api-key) so no literal key
# lands in the manifest/etcd. When unset, secrets are forwarded as resolved values
# from the pod env (still env, never argv).
_ENV_PROVIDER_SECRET_NAME = "TFACTORY_VERIFY_PROVIDER_SECRET_NAME"  # noqa: S105 - env var name


# Run limits read by run_guard inside the Job's agent session (#1515).
_RUN_LIMIT_PREFIXES = (
    "TFACTORY_ACT_GUARDRAIL",
    "TFACTORY_RUN_TOKEN_CEILING",
    "TFACTORY_MAX_TURNS",
    "TFACTORY_GUARDRAIL_",
)


def _run_limit_env() -> list[dict[str, str]]:
    return [
        {"name": n, "value": v}
        for n, v in sorted(os.environ.items())
        if v and n.startswith(_RUN_LIMIT_PREFIXES)
    ]


def resolve_verify_image(fallback_image: str) -> str:
    """Resolve the image for the verify-orchestration Job (TFactory #466).

    The orchestration Job runs ``python -m agents.verify_pipeline`` and so must
    land on an image that ships the TFactory ``agents`` package (the runtime
    image), never the thin nix-runner image (which has no ``agents`` →
    ``ModuleNotFoundError``). See the module-level note for precedence.

    ``fallback_image`` is the thin nix-runner image; it is returned only as a
    last resort (with a WARNING) so the manifest stays buildable in dev/test
    where neither image env is set.
    """
    explicit = os.environ.get(_ENV_VERIFY_IMAGE, "").strip()
    if explicit:
        return explicit
    running = os.environ.get(_ENV_RUNNING_IMAGE, "").strip()
    if running:
        return running
    _log.warning(
        "[verify-dispatch] neither %s nor %s set — falling back to the thin nix "
        "runner image %r for the verify-orchestration Job. That image has no "
        "`agents` package and will fail with ModuleNotFoundError; set %s (or the "
        "chart-injected %s) to the TFactory runtime image.",
        _ENV_VERIFY_IMAGE,
        _ENV_RUNNING_IMAGE,
        fallback_image,
        _ENV_VERIFY_IMAGE,
        _ENV_RUNNING_IMAGE,
    )
    return fallback_image


def resolve_backend_path() -> str:
    """Absolute path of the TFactory backend dir inside the verify image.

    Set on the Job's PYTHONPATH so ``python -m agents.verify_pipeline`` resolves
    the ``agents`` package. Defaults to the image's baked layout; gitops can
    override via ``APP_BACKEND_PATH``.
    """
    return os.environ.get(_ENV_BACKEND_PATH, "").strip() or _DEFAULT_BACKEND_PATH


def _oauth_secret_ref() -> tuple[str, str] | None:
    """Return ``(secret_name, secret_key)`` for the OAuth token, or None.

    The preferred injection path: when ``TFACTORY_VERIFY_OAUTH_SECRET_NAME`` is
    set the verify Job sources ``CLAUDE_CODE_OAUTH_TOKEN`` via
    ``valueFrom.secretKeyRef`` so the literal token never lands in the manifest /
    etcd. The key defaults to ``oauth-token`` and is overridable via
    ``TFACTORY_VERIFY_OAUTH_SECRET_KEY``.
    """
    name = os.environ.get(_ENV_OAUTH_SECRET_NAME, "").strip()
    if not name:
        return None
    key = os.environ.get(_ENV_OAUTH_SECRET_KEY, "").strip() or _DEFAULT_OAUTH_SECRET_KEY
    return name, key


def _resolve_oauth_token() -> str | None:
    """Resolve the Claude Code OAuth token the in-pod control plane would use.

    Delegates to ``core.auth.get_auth_token`` so the verify Job's resolution order
    matches the control plane exactly (env → TFactory profiles → ~/.claude
    credentials file → keychain). Returns None when no token is resolvable (the
    Job is then dispatched without it and the same fail-closed ValueError surfaces
    inside the Job, rather than silently running unauthenticated).
    """
    from core.auth import get_auth_token  # noqa: PLC0415 - lazy by design

    return get_auth_token()


def _oauth_env_entry() -> dict[str, Any] | None:
    """Build the ``CLAUDE_CODE_OAUTH_TOKEN`` env entry for the verify Job.

    Prefers a ``secretKeyRef`` (no literal token in the manifest); falls back to a
    resolved ``value`` from ``core.auth`` (still env, never argv). Returns None
    when neither a Secret is configured nor a token resolves — the Job then runs
    without the credential and fails closed inside (``No OAuth token found``)
    instead of being given a blank/poison value.
    """
    ref = _oauth_secret_ref()
    if ref is not None:
        name, key = ref
        return {
            "name": _OAUTH_TOKEN_ENV,
            "valueFrom": {"secretKeyRef": {"name": name, "key": key}},
        }
    token = _resolve_oauth_token()
    if token:
        return {"name": _OAUTH_TOKEN_ENV, "value": token}
    # NOTE: the Secret-name env var is named as a STATIC string literal in the
    # message below (not passed as a logging arg). The constant
    # ``_ENV_OAUTH_SECRET_NAME`` is the env-var NAME ("TFACTORY_VERIFY_OAUTH_..."),
    # never a credential value — but CodeQL's clear-text-logging heuristic taints
    # any ``*SECRET*``-named symbol that reaches a logger. Inlining the literal
    # keeps the message identical while removing the (mis-flagged) symbol from the
    # log call. No token value is ever logged here: this branch only runs when no
    # token resolves, and a resolved token only lands in a Job env entry.
    _log.warning(
        "[verify-dispatch] no OAuth credential for the verify Job: neither "
        "TFACTORY_VERIFY_OAUTH_SECRET_NAME is set nor a token resolves via "
        "core.auth (env/profiles/~/.claude/keychain). The verify Job will fail "
        "closed with 'No OAuth token found'. Set TFACTORY_VERIFY_OAUTH_SECRET_NAME "
        "to a Secret with a flat token key, or ensure the credential is resolvable "
        "in the control-plane pod."
    )
    return None


def _env_to_secret_key(var: str) -> str:
    """Map an env var name to its kebab-case Secret key (OPENAI_API_KEY ->
    openai-api-key)."""
    return var.lower().replace("_", "-")


# Factory#1959 stage 2: with TFACTORY_MODEL_GATEWAY_URL set the Job reaches the
# OpenAI-compatible plane only through the model gateway, so the direct
# OpenAI-compatible and Ollama keys and the direct base URL are not forwarded
# (literal or Secret reference). OPENAI_API_KEY stays: the Codex provider seeds
# its auth from it and cannot use the gateway (plane C, owner decision in #1959).
_ENV_GATEWAY_URL = "TFACTORY_MODEL_GATEWAY_URL"
_ENV_GATEWAY_TOKEN = "TFACTORY_MODEL_GATEWAY_TOKEN"  # noqa: S105 - env var name
_GATEWAY_TOKEN_SECRET_KEY = "model-gateway-token"  # noqa: S105 - Secret key name
_NO_TOKEN = "gateway-token-not-configured"  # noqa: S105 - placeholder, not a secret
_GATEWAY_REPLACED: frozenset[str] = frozenset(
    {
        "OPENAI_COMPATIBLE_API_KEY",
        "OPENAI_COMPATIBLE_BASE_URL",
        "OLLAMA_API_KEY",
    }
)


def _gateway_env_entries(gateway_url: str, secret_name: str) -> list[dict[str, Any]]:
    """Base URL (origin; the provider appends /v1) and client token for the Job."""
    out: list[dict[str, Any]] = [
        {"name": "OPENAI_COMPATIBLE_BASE_URL", "value": gateway_url}
    ]
    if secret_name:
        out.append(
            {
                "name": "OPENAI_COMPATIBLE_API_KEY",
                "valueFrom": {
                    "secretKeyRef": {
                        "name": secret_name,
                        "key": _GATEWAY_TOKEN_SECRET_KEY,
                        # Required: a Job that starts without it would let the
                        # provider fall back to OPENAI_API_KEY.
                        "optional": False,
                    }
                },
            }
        )
    else:
        # Never omit the key: phase_config falls back to OPENAI_API_KEY. A
        # placeholder makes the gateway answer 401 instead.
        token = os.environ.get(_ENV_GATEWAY_TOKEN, "").strip() or _NO_TOKEN
        out.append({"name": "OPENAI_COMPATIBLE_API_KEY", "value": token})
    return out


def _posts_to_gitlab(identity_env: str) -> bool:
    """Whether this task's Job may post a merge request note (#1953)."""
    if not truthy(os.environ.get("TFACTORY_TRIAGER_PR_COMMENT")):
        return False
    record = (json.loads(identity_env) or {}).get("record") or {}
    return (record.get("values") or {}).get("provider") == "gitlab"


def _provider_env_entries(*, gitlab: bool = False) -> list[dict[str, Any]]:
    """Provider/runtime env entries to forward to the verify Job, when set.

    Forwards the full provider/runtime set (Claude SDK custom endpoint + model
    overrides AND the non-Claude provider keys/base-urls the evaluator reads from
    env) so a verify routed to ANY provider resolves the same credentials the
    in-pod control plane does — not just Claude.

    Secrets (API keys/tokens) are sourced via ``secretKeyRef`` when an env-Secret
    is configured (``TFACTORY_VERIFY_PROVIDER_SECRET_NAME``) so no literal lands in
    the manifest; otherwise they are forwarded as resolved values from the pod env
    (still ``env``, never argv). Non-secret config (base URLs / model defaults /
    provider name) is always forwarded as a plain value. Only pod-set vars are
    emitted; ``ANTHROPIC_API_KEY`` is never in the set (no silent API billing).
    """
    secret_name = os.environ.get(_ENV_PROVIDER_SECRET_NAME, "").strip()
    gateway_url = os.environ.get(_ENV_GATEWAY_URL, "").strip().rstrip("/")
    out: list[dict[str, Any]] = []
    for var in _SDK_PASSTHROUGH_ENV:
        if var.startswith("GITLAB_") and not gitlab:
            continue
        if gateway_url and var in _GATEWAY_REPLACED:
            continue
        is_secret = var in _PROVIDER_SECRET_ENV
        # Secrets can come from the env-Secret even if not literally set on the
        # pod; non-secrets only forward when present on the pod env.
        if is_secret and secret_name:
            out.append(
                {
                    "name": var,
                    "valueFrom": {
                        "secretKeyRef": {
                            "name": secret_name,
                            "key": _env_to_secret_key(var),
                            "optional": True,
                        }
                    },
                }
            )
            continue
        if var in _SECRET_REF_ONLY_ENV:
            continue
        val = os.environ.get(var)
        if val:
            out.append({"name": var, "value": val})
    if gateway_url:
        out.extend(_gateway_env_entries(gateway_url, secret_name))
    return out


def _pythonpath_for(backend_path: str) -> str:
    """PYTHONPATH value for the verify Job: backend dir + web-server sibling.

    ``python -m agents.verify_pipeline`` needs the backend (``agents``) on the
    path; the pipeline's terminal store write additionally imports ``server.*``
    from the web-server sibling app (``…/apps/web-server``). Both go on the path,
    backend first. The web-server dir is derived from the backend's parent so a
    gitops override of ``APP_BACKEND_PATH`` keeps them co-located.
    """
    web_server = str(Path(backend_path).parent / _WEB_SERVER_DIRNAME)
    return f"{backend_path}:{web_server}"


def verify_exec_mode() -> str:
    """Return the verify execution mode: ``inpod`` (default) or ``kubejob``.

    Opt in to the Phase-2 Job-per-verify split with ``TFACTORY_VERIFY_EXEC=kubejob``.
    Any other value (incl. unset) keeps today's in-pod path, so the split is
    strictly additive and off by default.
    """
    return _KUBEJOB if os.environ.get("TFACTORY_VERIFY_EXEC") == _KUBEJOB else _INPOD


def _short(job_id: str) -> str:
    """k8s-safe readable tail and full-id hash (DNS-1123, <=26 chars).

    The hub canonical's shortener (Factory#483). This was a byte-identical
    hand-copy; keeping the local name keeps every call site unchanged while the
    behaviour now comes from the file the drift gate compares.
    """
    return job_dispatch._short(job_id)


def verify_job_name(job_id: str) -> str:
    """Job name ``factory-tfactory-<job_id_short>`` (DNS-1123 safe)."""
    return job_dispatch.job_name(SERVICE, job_id)


def _verify_command(
    spec_subpath: str,
    project_subpath: str,
    job_id: str,
    correlation_key: str | int | None,
    mount: str,
) -> str:
    """The command the Job runs inside ``nix develop`` to perform the verify.

    Runs the orchestration entrypoint against the unpacked spec + project. The
    paths are relative to the worktree mount (``/work``) so they resolve inside
    the Job regardless of the host data root.
    """
    spec = f"{mount}/{spec_subpath}" if spec_subpath else mount
    project = f"{mount}/{project_subpath}" if project_subpath else mount
    parts = [
        "python",
        "-m",
        _VERIFY_MODULE,
        "--spec",
        spec,
        "--project",
        project,
        "--job-id",
        job_id,
    ]
    if correlation_key is not None:
        parts += ["--correlation-key", str(correlation_key)]
    return " ".join(parts)


@dataclass(frozen=True)
class VerifyDispatch:
    """Result of dispatching a verify Job: the durable coordinates the control
    plane reconciles against."""

    job_id: str
    job_name: str
    namespace: str
    worker_ref: dict[str, Any]


@dataclass(frozen=True)
class VerifyJobConfig:
    """Inputs for the verify-orchestration Job manifest.

    A dataclass (mirroring the hub ``job_dispatch.JobSpec``) so the pure builder
    keeps a single parameter and stays within the strict arg cap. Short scalars
    only — never the contract blob (that lives in the packed workspace)."""

    job_id: str
    image: str
    spec_subpath: str
    project_subpath: str
    workspace_uri: str
    namespace: str = "factory"
    service_account: str = "tfactory-sandbox"
    nix_store_pvc: str | None = None
    correlation_key: str | int | None = None
    dispatch_id: str | None = None
    database_url_env: str = "DATABASE_URL"
    mount: str = "/work"
    timeout: int = 3600
    ttl_seconds: int = 300
    nix_develop: bool = True
    # PYTHONPATH entry so ``python -m agents.verify_pipeline`` imports the TFactory
    # backend (the ``agents`` package) on the verify image. The verify Job runs the
    # TFactory backend, not the SUT, so it needs the backend on the path. Defaults
    # to the image's baked backend layout.
    backend_path: str = _DEFAULT_BACKEND_PATH
    # Mount-relative dir that holds the per-task ``flake.nix`` materialized before
    # dispatch. The verify Job ``nix develop``s THIS dir (not the data root) — the
    # data root is mounted at ``mount`` so spec+project resolve, but the flake is
    # materialized into the project worktree (like the lane path), so the develop
    # ref must point there. Defaults to the project subpath.
    flake_subpath: str | None = None
    # The ingest identity record for the Job, or "null" (#1825).
    source_identity: str = "null"


# -- file-auth CLI credential seeding (#481) --------------------------------- #
# Mirror of AIFactory #690 for the verify Job: file-auth providers
# (codex/gemini-oauth/copilot) authenticate via credential FILES seeded in-pod
# by the control-plane seed-creds path, NOT env. A fresh verify Job pod has
# none, so a verify routed to a file-auth provider fails in-Job. Opt-in via a
# configured secret name (default off → the env-auth path #480 is unchanged, and
# dev/test without the secret are unaffected). The control plane sets
# TFACTORY_VERIFY_CLI_CREDS_SECRET=factory-cli-creds.
_ENV_CLI_CREDS_SECRET = "TFACTORY_VERIFY_CLI_CREDS_SECRET"  # noqa: S105 - env var name
# Verify image HOME (data_root /home/nonroot/.tfactory) — where the CLIs look.
_VERIFY_HOME = "/home/nonroot"
# (secret key in the cli-creds secret  ->  path under HOME). Mirrors the
# control-plane seed-creds initContainer in factory-gitops.
_CLI_CRED_FILES: tuple[tuple[str, str], ...] = (
    ("claude-credentials.json", ".claude/.credentials.json"),
    ("codex-auth.json", ".codex/auth.json"),
    ("copilot-apps.json", ".config/github-copilot/apps.json"),
    ("gemini-oauth_creds.json", ".gemini/oauth_creds.json"),
)
# emptyDir home dirs shared between the seed initContainer and the verify container.
_SEED_HOME_VOLUMES: tuple[tuple[str, str], ...] = (
    ("cc-claude", f"{_VERIFY_HOME}/.claude"),
    ("cc-codex", f"{_VERIFY_HOME}/.codex"),
    ("cc-gemini", f"{_VERIFY_HOME}/.gemini"),
    ("cc-config", f"{_VERIFY_HOME}/.config"),
)


def _inject_verify_seed_creds(manifest: dict[str, Any]) -> None:
    """Add a ``seed-creds`` initContainer that materializes the file-auth CLI
    credentials into the verify Job pod (#481, mirrors AIFactory #690). No-op
    unless a secret name is configured. Mutates the manifest in place. Pure
    (env-only) → unit-testable.
    """
    secret = os.environ.get(_ENV_CLI_CREDS_SECRET, "").strip()
    if not secret:
        return  # default off: env-auth-only path (#480) unchanged
    pod = manifest["spec"]["template"]["spec"]
    home_mounts = [{"name": n, "mountPath": p} for n, p in _SEED_HOME_VOLUMES]

    volumes = pod.setdefault("volumes", [])
    for name, _path in _SEED_HOME_VOLUMES:
        volumes.append({"name": name, "emptyDir": {}})
    volumes.append({"name": "cli-creds", "secret": {"secretName": secret}})

    # cp is tolerant (a partial secret must not fail the whole verify): only copy
    # files that exist, and never let a missing one abort via ``set -e``.
    mkdirs = " ".join(
        f"{_VERIFY_HOME}/{d}"
        for d in (".claude", ".codex", ".gemini", ".config/github-copilot")
    )
    lines = [f"mkdir -p {mkdirs}"]
    lines += [
        f"[ -f /seed/{key} ] && cp /seed/{key} {_VERIFY_HOME}/{rel} || true"
        for key, rel in _CLI_CRED_FILES
    ]
    lines.append(
        f"chmod -R g+rwX {_VERIFY_HOME}/.claude {_VERIFY_HOME}/.codex "
        f"{_VERIFY_HOME}/.gemini {_VERIFY_HOME}/.config || true"
    )
    # Same hardened container securityContext as the lane/seed containers
    # (#651): no escalation, drop ALL + the co-mount add-backs. busybox runs as
    # root (required today: the emptyDir home volumes are root-owned and the
    # copied files stay world-readable for the nonroot verify container).
    from tools.runners.kube_sandbox import (  # noqa: PLC0415 - lazy by design
        CONTAINER_SECURITY_CONTEXT,
    )

    pod.setdefault("initContainers", []).append(
        {
            "name": "seed-creds",
            "image": "busybox:1.36",
            "command": ["sh", "-c"],
            "args": ["\n".join(lines)],
            "securityContext": dict(CONTAINER_SECURITY_CONTEXT),
            "volumeMounts": [
                *home_mounts,
                {"name": "cli-creds", "mountPath": "/seed", "readOnly": True},
            ],
        }
    )
    pod["containers"][0].setdefault("volumeMounts", []).extend(home_mounts)


def build_verify_job_manifest(cfg: VerifyJobConfig) -> dict[str, Any]:
    """Build the k8s Job manifest that runs the verify orchestration. Pure.

    Wraps the proven ``kube_sandbox.build_job_manifest`` (warm ``/nix`` store,
    packed workspace, no API-token automount) and then layers the
    orchestration-Job specifics §3 requires that the lane builder does not:
      - the dedicated ``tfactory-sandbox`` service account (the verify Job writes
        its own job-state row + may touch the cluster, unlike a pure lane);
      - the short scalar env the Job needs to find its durable row + import the
        backend: ``JOB_ID``, ``CORRELATION_KEY``, ``FACTORY_SERVICE``,
        ``DATABASE_URL`` (passed through so the store write lands in the same
        Postgres), and ``PYTHONPATH`` (the backend + web-server dirs so
        ``agents`` / ``server`` import);
      - the LLM credential the evaluator/test-gen needs (#466 env round-4):
        ``CLAUDE_CODE_OAUTH_TOKEN`` via ``secretKeyRef`` when a Secret is
        configured (no literal token in the manifest), else a value resolved from
        ``core.auth`` — always via container ``env``, never argv (cf. #477) — plus
        the SDK provider/runtime passthrough env so custom endpoints / model maps
        resolve as they do in-pod;
      - the verify command ``python -m agents.verify_pipeline``. By default this
        runs directly on the verify image (``cfg.image`` — the TFactory runtime
        image, which ships ``agents``); the orchestration does not nix-develop
        (the per-lane test Jobs it spawns do). When ``cfg.nix_develop`` is set it
        is wrapped in ``nix develop path:.../#default`` for callers that want the
        toolchain from a per-task flake instead.
    """
    from tools.runners.kube_sandbox import (  # noqa: PLC0415 - lazy by design
        build_job_manifest,
    )

    name = verify_job_name(cfg.job_id)
    verify_cmd = _verify_command(
        cfg.spec_subpath,
        cfg.project_subpath,
        cfg.job_id,
        cfg.correlation_key,
        cfg.mount,
    )
    if cfg.nix_develop:
        # path: (not a bare ref) — a bare flake ref hits nix's git fetcher and
        # breaks on the Job-root vs worktree-uid mismatch (RFC-0016 §4.1 gotcha).
        # The flake lives in the project worktree (materialized before dispatch,
        # like the lane path), so develop THAT dir — not the data root, which has
        # no flake.nix and would fail with "flake.nix does not exist" at /work.
        flake_sub = (
            cfg.flake_subpath
            if cfg.flake_subpath is not None
            else (cfg.project_subpath)
        )
        flake_dir = f"{cfg.mount}/{flake_sub}" if flake_sub else cfg.mount
        inner = (
            f"nix develop path:{flake_dir}#default --command bash -c {_shq(verify_cmd)}"
        )
    else:
        inner = verify_cmd

    manifest = build_job_manifest(
        name,
        cfg.image,
        [inner],
        namespace=cfg.namespace,
        timeout=cfg.timeout,
        ttl_seconds=cfg.ttl_seconds,
        workdir=cfg.mount,
        nix_store_pvc=cfg.nix_store_pvc,
        workspace_uri=cfg.workspace_uri,
    )

    pod_spec = manifest["spec"]["template"]["spec"]
    # The verify Job (unlike a pure lane) writes its job-state row, so it gets the
    # dedicated SA. It ALSO dispatches nested per-lane Jobs (the Nix pytest/browser
    # lanes call ``create_namespaced_job`` via KubeJobSandbox), so it needs the SA
    # token actually mounted — otherwise the nested dispatch fails to authenticate
    # to the k8s API and the lane silently falls back to the host runner. Leaf lane
    # Jobs keep ``automountServiceAccountToken: False`` (they need no API).
    pod_spec["serviceAccountName"] = cfg.service_account
    pod_spec["automountServiceAccountToken"] = True

    env = [
        {"name": "JOB_ID", "value": cfg.job_id},
        {"name": "FACTORY_SERVICE", "value": SERVICE},
        # Always set: the Job reads no record file of its own (#1825).
        # Kubernetes expands "$(NAME)" in a value; "$$" is a literal "$".
        {"name": source_identity.ENV, "value": cfg.source_identity.replace("$", "$$")},
    ]
    # PYTHONPATH so ``python -m agents.verify_pipeline`` imports the TFactory
    # backend (``agents``) AND the web-server (``server.*``, for the terminal store
    # write) on the verify image. The orchestration Job runs the TFactory backend,
    # not the SUT. Without this the Job died ``ModuleNotFoundError: No module named
    # 'agents'`` (the thin nix runner has no backend; the runtime image does NOT
    # bake PYTHONPATH — the in-pod control plane runs from the web-server WORKDIR).
    # Set the dirs explicitly — no ``$(PYTHONPATH)`` self-ref: the image leaves
    # PYTHONPATH unset, so k8s would not expand it and the literal would poison the
    # path.
    if cfg.backend_path:
        env.append({"name": "PYTHONPATH", "value": _pythonpath_for(cfg.backend_path)})
    if cfg.correlation_key is not None:
        env.append({"name": "CORRELATION_KEY", "value": str(cfg.correlation_key)})
    if cfg.dispatch_id:
        env.append({"name": "TFACTORY_DISPATCH_ID", "value": cfg.dispatch_id})
    # WORKSPACE_URI is set by the sandbox builder; this says where to unpack it.
    # The pipeline needs both, because the --spec/--project arguments are absolute
    # paths under the mount, not relative to some implied cwd (#1159).
    env.append({"name": "WORKSPACE_ROOT", "value": cfg.mount})
    # Pass DATABASE_URL through so the Job's terminal write lands in the same
    # Postgres the control plane polls. Only when actually set (dev/SQLite omits).
    db_url = os.environ.get(cfg.database_url_env)
    if db_url:
        env.append({"name": cfg.database_url_env, "value": db_url})
    # Propagate the Nix-lane sandbox coordinates so the verify pipeline running
    # inside THIS Job can dispatch the nested per-task Nix Job
    # (run_pytest_lane_via_nix -> nix_runner_from_env reads these). They live on
    # the control-plane Deployment but are NOT inherited by the dispatched Job, so
    # without this ``nix_runner_from_env`` returns None inside the Job and the lane
    # silently falls back to the host runner — the RFC-0005 flake env then never
    # runs in the kubejob path. (The mounted SA token lets the nested create Job
    # authenticate; these tell it what image and Nix store to use.)
    for _nix_var in (
        "TFACTORY_NIX_RUNNER_IMAGE",
        "TFACTORY_NIX_STORE_PVC",
        # #623: MUST travel with TFACTORY_NIX_STORE_PVC. nix_runner_from_env runs
        # again inside the dispatched Job; if the flag does not reach it, it reads
        # False there and re-mounts the very RWO PVC the flag exists to drop —
        # the flip lands on the control plane and silently misses the nested Job.
        # That half-applied shape is precisely how AIFactory#840 broke its gate
        # lane (the build path was flipped, the gate path was not).
        "TFACTORY_NIX_IN_IMAGE",
        "TFACTORY_SANDBOX_NAMESPACE",
        # #1617: the nested lane Job needs the nix access-token Secret too.
        "TFACTORY_NIX_GITHUB_SECRET",
        "TFACTORY_NIX_GITHUB_SECRET_KEY",
    ):
        _nix_val = os.environ.get(_nix_var)
        if _nix_val:
            env.append({"name": _nix_var, "value": _nix_val})
    # Forward the triager side-effect flags so the verdict actually surfaces on
    # the PR from INSIDE this Job (#719). The evaluator+triager run in this verify
    # Job (TFACTORY_AUTO_TRIAGE), but the Job env is a curated allowlist — the
    # TFACTORY_TRIAGER_* flags live only on the control-plane Deployment, so
    # without this the triager reads them unset here and git_writer / pr_comment /
    # pr_status all fall back to dry-run: the verdict is computed but never posted.
    for _sfx_var in (
        "TFACTORY_TRIAGER_GIT_WRITE",
        "TFACTORY_TRIAGER_PR_COMMENT",
        "TFACTORY_PR_STATUS",
        # #1906. Not TFACTORY_HANDBACK_SEND: the control plane sends, after restore.
        "TFACTORY_HANDBACK_PREPARE",
    ):
        _sfx_val = os.environ.get(_sfx_var)
        if _sfx_val:
            env.append({"name": _sfx_var, "value": _sfx_val})
    # Same allowlist trap as the two blocks above, third instance (#1012). The
    # agent's OS-level bash sandbox (bubblewrap) defaults ON in core.client, and
    # the control-plane Deployment sets AIFACTORY_BASH_SANDBOX=false because this
    # is k3d. That value does NOT reach the dispatched Job, so the agent inside
    # re-enables bwrap, and this pod's own hardening then denies it: the pod
    # carries seccompProfile RuntimeDefault (kube_sandbox.POD_SECURITY_CONTEXT,
    # #651), which blocks unshare(CLONE_NEWUSER) — so every agent Bash call dies
    # with "bwrap: No permissions to create a new namespace", no test process
    # ever starts, and the run still reaches `triaged` with all five lanes
    # `pending`. Proven on the factory cluster by holding the pod spec fixed and
    # varying one field: RuntimeDefault + caps dropped -> EPERM; Unconfined +
    # caps dropped -> OK; RuntimeDefault + caps KEPT -> EPERM. Seccomp is the
    # cause and capabilities are irrelevant, so relaxing caps would fix nothing.
    # Propagating the operator's existing choice keeps this Job strictly more
    # confined than the control plane it inherits from (it additionally has
    # RuntimeDefault seccomp, dropped caps, a per-task NetworkPolicy and an
    # ephemeral filesystem), so nothing is weakened to make lanes runnable.
    # Fourth instance (#1515): the run limits are read in run_guard inside the
    # agent session, i.e. in this Job, so an operator override must travel too.
    env.extend(_run_limit_env())
    _bash_sandbox = os.environ.get("AIFACTORY_BASH_SANDBOX")
    if _bash_sandbox:
        env.append({"name": "AIFACTORY_BASH_SANDBOX", "value": _bash_sandbox})
    # LLM credential (TFactory #466 env round-4): the verify pipeline's evaluator
    # calls create_client → require_auth_token. Without it the Job died
    # ``ValueError: No OAuth token found``. Inject CLAUDE_CODE_OAUTH_TOKEN via the
    # container env — secretKeyRef when a Secret is configured (no literal in the
    # manifest/etcd), else a resolved value. NEVER argv (cf. #477). Plus the SDK
    # provider/runtime env so custom endpoints / model maps resolve as in-pod.
    oauth_env = _oauth_env_entry()
    if oauth_env is not None:
        env.append(oauth_env)
    env.extend(_provider_env_entries(gitlab=_posts_to_gitlab(cfg.source_identity)))
    # Trace context + OTLP config, so the verify Job's spans are children of the
    # span that dispatched it instead of a trace ending here (Factory#638). This
    # builder does not go through the hub's ``build_job_manifest`` — it wraps
    # ``kube_sandbox`` and assembles its own env — so it inherits none of
    # ``trace_env`` for free and has to ask for it explicitly.
    #
    # This line is HALF of the fix and is worthless on its own: it lands correct-
    # looking trace configuration, and a Job with nothing to open a span with
    # still ends the trace here while LOOKING instrumented. The other half is
    # ``agents.verify_pipeline`` calling ``job_tracing.init_agent_tracing()`` at
    # entry; the two must ship together. Factory#607's mutation is the proof that
    # configuration is not coverage — a FABRICATED traceparent still lands a
    # healthy-looking ``<service>-job`` span, under a trace nobody is watching.
    #
    # Adds nothing at all when this pod has no OTEL_EXPORTER_OTLP_ENDPOINT (dev,
    # tests, off-cluster), and no TRACEPARENT when there is no active span — an
    # unparented job span is volume with no question attached. The collector
    # credential crosses as a ``secretKeyRef``, never a literal.
    env.extend(job_dispatch.trace_env(SERVICE))
    container = pod_spec["containers"][0]
    # PREPEND, not assign: kube_sandbox already put WORKSPACE_URI on the container
    # for a packed dispatch (#1159), and overwriting the list dropped the one env
    # that tells the Job where its workspace is — it would have started against an
    # empty emptyDir and reported a verdict about nothing.
    container["env"] = [*container.get("env", []), *env]

    # Label the durable coordinates so a reconciler can list verify Jobs.
    manifest["metadata"].setdefault("labels", {})
    manifest["metadata"]["labels"].update(
        {"factory.io/job-id": _short(cfg.job_id), "factory.io/kind": KIND}
    )
    manifest["metadata"].setdefault("annotations", {}).update(
        job_dispatch.job_annotations(cfg.job_id)
    )
    # #481: seed file-auth CLI creds into the Job pod (opt-in; env-auth unchanged).
    _inject_verify_seed_creds(manifest)
    return manifest


def _shq(s: str) -> str:
    """POSIX single-quote a command (Factory#483: the hub canonical's quoter)."""
    return job_dispatch._shq(s)


# ── Dispatch (opt-in) ────────────────────────────────────────────────────────


class VerifyWorkspacePackError(RuntimeError):
    """The verify workspace could not be staged; no Job was applied."""


class VerifyNotRegisteredError(VerifyWorkspacePackError):
    """Dispatch stopped before anything recorded the failure; the caller must."""


async def dispatch_verify_job(  # noqa: PLR0913, PLR0915 - injectable seams, one launch sequence
    *,
    job_id: str,
    spec_dir: Path,
    project_dir: Path,
    correlation_key: str | int | None = None,
    sandbox: Any = None,
    store: Any = None,
    apply_fn: Any = None,
) -> VerifyDispatch | None:
    """Dispatch a verify Job for ``spec_dir`` and record its durable coordinates.

    Returns the ``VerifyDispatch`` (job/namespace/worker_ref), or ``None`` when the
    Nix-lane sandbox isn't configured (the caller then runs the in-pod path). A
    failed create never does that (#1850): a taken name fails the attempt at once,
    any other error leaves it to the reconciler. Writes a ``queued`` job-state row with
    ``worker_ref`` set to the Job *before* applying, so the control plane can
    reconcile by polling Postgres and the reaper can find an orphaned dispatch.

    The orchestration Job runs ``python -m agents.verify_pipeline`` on the
    **TFactory runtime image** (``resolve_verify_image``), NOT the thin nix-runner
    image — the orchestration runs the TFactory *backend*, which only the runtime
    image ships (the nix runner died ``ModuleNotFoundError: No module named
    'agents'``, TFactory #466). The orchestration Job does NOT itself nix-develop:
    it imports + runs the pipeline; the per-LANE test Jobs it then dispatches
    (run_evaluator → run_pytest_lane_via_nix → kube_sandbox) still run on the
    nix-runner image and get the SUT toolchain from ``nix develop`` there. So the
    entrypoint is a plain ``python -m agents.verify_pipeline`` with the backend on
    PYTHONPATH — mirroring AIFactory's #686/#671 "run the service's own image".
    The nix-runner ``sandbox`` is still used for the namespace / data-root
    coordinates (and to gate on TFACTORY_NIX_RUNNER_IMAGE so a config gap falls
    back to in-pod cleanly); only the orchestration image differs.

    ``sandbox`` / ``store`` / ``apply_fn`` are injectable for tests; in production
    they default to ``nix_runner_from_env()``, the durable store opened on a fresh
    engine bound to the calling loop, and the real ``create_namespaced_job`` apply.
    """
    if await asyncio.to_thread(source_identity.halt, spec_dir, "gen_functional"):
        raise VerifyWorkspacePackError("verify workspace identity mismatch")
    if sandbox is None:
        from agents.nix_env import nix_runner_from_env  # noqa: PLC0415 - lazy by design

        sandbox = nix_runner_from_env()
    if sandbox is None:
        _log.info(
            "[verify-dispatch] TFACTORY_NIX_RUNNER_IMAGE unset; "
            "cannot run verify as a k8s Job — caller should fall back to in-pod"
        )
        return None

    try:
        async with _store_for(store) as (s, _owned):
            previous = await s.get(job_id)
        baseline = await asyncio.to_thread(_pack_baseline, spec_dir)
    except Exception as exc:
        raise VerifyNotRegisteredError(
            "verify ownership unreadable (failure_kind=environment)"
        ) from exc
    workspace_uri = await asyncio.to_thread(
        _pack_workspace_for,
        job_id=job_id,
        spec_dir=spec_dir,
        project_dir=project_dir,
        sandbox=sandbox,
        correlation_key=correlation_key,
    )
    if workspace_uri is None:
        reason = "verify workspace pack failed (failure_kind=environment)"
        try:
            await _fail_unpacked_dispatch(
                job_id, spec_dir, correlation_key, store, reason, baseline, previous
            )
        except Exception as exc:
            # An uncertain ownership check cannot authorize an in-pod fallback.
            raise VerifyNotRegisteredError(reason) from exc
        raise VerifyWorkspacePackError(reason)

    namespace = getattr(sandbox, "namespace", "factory")
    name = verify_job_name(job_id)
    create_pending_until = _wall_time() + _CREATE_GRACE_SECONDS
    worker_ref = {
        "dispatch_id": uuid4().hex,
        "create_pending_until": create_pending_until,
        "kind": "k8s-job",
        "namespace": namespace,
        "job_name": name,
        "node": None,
        # #767: the reaper marks the durable row stuck but had no way to reach
        # the workspace, so a deadline-killed Job left status.json saying
        # "evaluating" forever — indistinguishable from still working, and with
        # the Job GC'd 5 minutes later there was nothing left to explain it.
        # This is the control plane's own path (the Job mounts it elsewhere via
        # spec_subpath), which is exactly what the control-plane reaper needs.
        "spec_dir": str(spec_dir),
    }
    worker_ref |= {
        "job_id": job_id,
        "workspace_uri": workspace_uri,
        "project_dir": str(project_dir),
        # Lets the reaper leave a rerun of this attempt alone (#1853).
        "rerun_count": int((baseline[1] or {}).get("rerun_count") or 0),
    }

    # Build the verify-orchestration manifest from the sandbox coordinates and
    # apply it. The manifest carries the dedicated SA + JOB_ID/CORRELATION_KEY/
    # DATABASE_URL/PYTHONPATH env the Job needs to import the backend and write its
    # own terminal row. The image is the TFactory RUNTIME image (resolve_verify_
    # image), not the thin nix runner — the orchestration runs the `agents` package.
    # No flake is materialized here and the orchestration does NOT nix-develop: the
    # per-lane test Jobs it dispatches materialize + nix-develop their own flake.
    spec_subpath = _pvc_subpath(spec_dir, sandbox)
    project_subpath = _pvc_subpath(project_dir, sandbox)
    verify_image = resolve_verify_image(getattr(sandbox, "image", ""))
    try:
        identity_env = await asyncio.to_thread(source_identity.job_env, spec_dir)
    except (OSError, ValueError) as exc:
        raise VerifyNotRegisteredError("verify identity record unreadable") from exc
    cfg = VerifyJobConfig(
        job_id=job_id,
        image=verify_image,
        spec_subpath=spec_subpath,
        project_subpath=project_subpath,
        namespace=namespace,
        nix_store_pvc=getattr(sandbox, "nix_store_pvc", None),
        correlation_key=correlation_key,
        backend_path=resolve_backend_path(),
        # The orchestration Job runs the verify pipeline directly on the runtime
        # image (it imports the backend); only the lanes it spawns nix-develop.
        nix_develop=False,
        workspace_uri=workspace_uri,
        source_identity=identity_env,
        dispatch_id=str(worker_ref["dispatch_id"]),
    )
    manifest = build_verify_job_manifest(cfg)
    _log.info(
        "[verify-dispatch] dispatching verify Job %s (spec=%s project=%s)",
        name,
        spec_subpath,
        project_subpath,
    )
    manifest["metadata"]["annotations"][_ATTEMPT_ANNOTATION] = worker_ref["dispatch_id"]
    try:
        await _record_dispatch(
            job_id,
            spec_dir=spec_dir,
            correlation_key=correlation_key,
            worker_ref=worker_ref,
            previous=previous,
            previous_workspace=baseline[0],
            store=store,
        )
        await asyncio.to_thread(_mark_spec_verifying, spec_dir, worker_ref)
    except Exception as exc:
        unregistered = isinstance(exc, VerifyNotRegisteredError)
        kind = VerifyNotRegisteredError if unregistered else VerifyWorkspacePackError
        raise kind(
            "verify ownership registration failed (failure_kind=environment)"
        ) from exc
    if _wall_time() + _CREATE_REQUEST_SECONDS >= create_pending_until:
        raise VerifyWorkspacePackError(
            "verify ownership registration exhausted the Job create window"
        )
    try:
        async with asyncio.timeout(_CREATE_REQUEST_SECONDS):
            await _apply_verify_job(manifest, namespace, apply_fn=apply_fn)
    except TimeoutError:
        # Kubernetes may have accepted the create without returning a response.
        # Let the reconciler observe this attempt before it can start another.
        _log.warning("[verify-dispatch] create outcome unknown for Job %s", name)
    except Exception as exc:  # noqa: BLE001 - every outcome ends this attempt
        # Never verify in-container instead (#1850): the tests would block the
        # event loop until the liveness probe restarts the server.
        _log.warning(
            "[verify-dispatch] create of verify Job %s failed", name, exc_info=True
        )
        if getattr(exc, "status", None) == _HTTP_CONFLICT:
            # This attempt has no Job, and the probe reads the Job that holds the
            # name as ours and running, so only this can end the attempt. The
            # receipt lets the reconciler finish it after a store failure.
            await _end_rejected_dispatch(
                job_id,
                worker_ref,
                int((baseline[1] or {}).get("rerun_count") or 0),
                data_root=str(getattr(sandbox, "data_root", _DEFAULT_DATA_ROOT)),
                store=store,
            )
    return VerifyDispatch(
        job_id=job_id, job_name=name, namespace=namespace, worker_ref=worker_ref
    )


async def _end_rejected_dispatch(
    job_id: str,
    ref: dict[str, Any],
    rerun_count: int,
    *,
    data_root: str,
    store: Any,
) -> None:
    """Fail an attempt whose Job name is held; a later rerun is left alone."""
    reason = "verify Job name is taken by another Job"
    pending = None
    try:
        pending = await _stage_publication(
            job_id,
            ref,
            reason,
            data_root=data_root,
            create_rejected=True,
            rerun_count=rerun_count,
        )
    except OSError:
        _log.warning("[verify-dispatch] no receipt for %s", job_id, exc_info=True)
    async with _store_for(store) as (s, _owned):
        if pending is not None:
            await _finish_orphan_retry(s, pending)
            return
        rec = await s.mark_stuck(job_id, reason, expected_worker_ref=ref)
        if rec is not None:
            await asyncio.to_thread(
                _mark_spec_reaped, rec, reason, rerun_count=rerun_count
            )


async def _apply_verify_job(
    manifest: dict[str, Any], namespace: str, *, apply_fn: Any = None
) -> None:
    """Fire-and-forget create the verify Job (reconcile-by-poll owns the rest).

    Unlike the synchronous sandbox lane (``KubeJobSandbox.run`` applies, watches,
    then deletes), the verify Job is created and left to run: it writes its own
    terminal job-state row and is GC'd by ``ttlSecondsAfterFinished``. The control
    plane reconciles + reaps by polling Postgres, so no watch loop is held here.

    ``apply_fn(namespace, manifest)`` is injectable for tests; production loads
    the in-cluster (or kubeconfig) client lazily and calls ``create_namespaced_job``.
    """
    if apply_fn is not None:
        await apply_fn(namespace, manifest)
        return
    clock = asyncio.get_running_loop().time
    clear_until = clock() + _CREATE_REQUEST_SECONDS - _REPLACE_MARGIN_SECONDS
    api, batch = await _k8s_batch()
    try:
        try:
            await batch.create_namespaced_job(namespace, manifest)
        except Exception as exc:
            if getattr(exc, "status", None) != _HTTP_CONFLICT:
                raise
            try:
                # Ends before the caller's limit: a timeout there means "the create
                # may have landed", and here it certainly did not.
                async with asyncio.timeout_at(clear_until):
                    state = await _clear_job_name(batch, manifest, namespace)
            except Exception:  # noqa: BLE001 - report the conflict, not the clean-up
                _log.warning("[verify-dispatch] Job clean-up failed", exc_info=True)
                raise exc from None
            if state == "held":
                raise
            if state == "free":
                await batch.create_namespaced_job(namespace, manifest)
    finally:
        await api.close()


async def _clear_job_name(batch: Any, manifest: dict[str, Any], namespace: str) -> str:
    """Delete the finished Job of the same task that holds this manifest's name.

    Returns ``free`` (create again), ``ours`` (this attempt's create had landed) or
    ``held`` (a running or foreign Job, which is never deleted).
    """
    meta = manifest["metadata"]
    name = meta["name"]
    try:
        job = await batch.read_namespaced_job(name, namespace)
        found = getattr(job.metadata, "annotations", None) or {}
        attempt = meta["annotations"][_ATTEMPT_ANNOTATION]
        if found.get(_ATTEMPT_ANNOTATION) == attempt:
            return "ours"
        if job_dispatch.job_owner(job) != job_dispatch.job_owner(manifest) or not (
            _has_condition(job, "Complete") or _has_condition(job, "Failed")
        ):
            return "held"
        uid = job.metadata.uid
        await batch.delete_namespaced_job(
            name,
            namespace,
            body={"propagationPolicy": "Background", "preconditions": {"uid": uid}},
        )
        # Bounded by the caller's timeout.
        while job.metadata.uid == uid:
            await asyncio.sleep(_REPLACE_POLL_SECONDS)
            job = await batch.read_namespaced_job(name, namespace)
    except Exception as exc:
        if getattr(exc, "status", None) != _HTTP_NOT_FOUND:
            raise
    return "free"


def _has_condition(job: Any, kind: str) -> bool:
    conditions = getattr(getattr(job, "status", None), "conditions", None) or ()
    return any(
        getattr(c, "type", None) == kind and getattr(c, "status", None) == "True"
        for c in conditions
    )


async def _k8s_batch() -> tuple[Any, Any]:
    """Load kube config (in-cluster, kubeconfig fallback) and return ``(api, batch)``.

    Isolates the untyped ``kubernetes_asyncio`` API behind a single ``Any`` seam so
    mypy --strict stays clean whether or not the (stub-less) package is installed,
    and the lazy import keeps the backend importable without a cluster.
    """
    k8s: Any = _import_kubernetes_asyncio()
    client, config = k8s.client, k8s.config
    try:
        config.load_incluster_config()
    except Exception:  # noqa: BLE001 - dev/test fallback
        await config.load_kube_config()
    api = client.ApiClient()
    return api, client.BatchV1Api(api)


def _import_kubernetes_asyncio() -> Any:
    """Lazily import the (untyped, stub-less) ``kubernetes_asyncio`` package."""
    import importlib  # noqa: PLC0415 - lazy by design

    return importlib.import_module("kubernetes_asyncio")


def _pack_workspace_for(
    *,
    job_id: str,
    spec_dir: Path,
    project_dir: Path,
    sandbox: Any,
    correlation_key: str | int | None,
) -> str | None:
    """Pack the spec workspace to object storage for a packed dispatch (#1159)."""
    from agents.verify_workspace import (  # noqa: PLC0415 - lazy by design
        pack_for_dispatch,
    )

    return pack_for_dispatch(
        spec_dir=spec_dir,
        project_dir=project_dir,
        data_root=getattr(sandbox, "data_root", _DEFAULT_DATA_ROOT),
        job_id=job_id,
        correlation_key=correlation_key,
    )


def _pvc_subpath(path: Path, sandbox: Any) -> str:
    """PVC-relative subpath for ``path`` under the sandbox data root, or ''."""
    from tools.runners.kube_sandbox import pvc_subpath  # noqa: PLC0415 - lazy by design

    data_root = getattr(sandbox, "data_root", _DEFAULT_DATA_ROOT)
    sub = pvc_subpath(str(path), data_root)
    return sub or ""


@asynccontextmanager
async def _store_for(store: Any) -> AsyncIterator[tuple[Any, bool]]:
    """Yield a durable job-state store + whether we own its session.

    When the caller injects a ``store`` (tests, or a request-scoped store) we use
    it and own nothing. Otherwise we open the web-server durable store on a
    **fresh engine bound to the current running loop** (the control plane / reaper
    isn't request-scoped). The web-server package is a sibling app not on the
    backend's import path at type-check time, so the import is lazy + ignored for
    mypy; at runtime it resolves in the pod.

    Why a fresh engine and not the process-global ``async_session_factory``:
    asyncpg (and aiosqlite) bind a connection to the loop that created it, so a
    pooled connection from the app's main-loop engine raises ``RuntimeError: got
    Future attached to a different loop`` when reused from the **blocking dispatch
    path**, which runs on its own private loop in a worker thread (see
    ``gen_functional._run_dispatch_blocking``). Creating the engine here means its
    connections are always opened on the loop that uses them. This mirrors how
    PFactory's durable store keeps DB I/O on a single, owned loop (PFactory #220).
    The owned engine is disposed when the context exits so no connection leaks.
    """
    if store is not None:
        yield store, False
        return
    from server.services import (  # type: ignore[import-not-found]  # noqa: PLC0415
        job_state_store as jss,
    )

    engine, factory = _fresh_store_engine()
    try:
        async with factory() as session:
            yield jss.get_job_state_store(session), True
    finally:
        await engine.dispose()


def _fresh_store_engine() -> tuple[Any, Any]:
    """Build a throwaway async engine + sessionmaker bound to the current loop.

    Reuses the web-server's resolved ``DATABASE_URL`` + driver connect-args so the
    fresh engine targets the same Postgres (or SQLite-dev fallback) the app uses —
    only the *loop affinity* differs. asyncpg/aiosqlite connections are created
    lazily on first use, i.e. on whichever loop drives the session, so opening the
    engine on the dispatch's private loop keeps every Future on that one loop.

    The SQLAlchemy async API is reached through a single ``Any`` seam
    (:func:`_import_sqlalchemy_async`) — the same shape as
    :func:`_import_kubernetes_asyncio` — so mypy --strict stays clean whether or
    not the SQLAlchemy stubs are installed in the lint env (the ratchet installs
    deps best-effort), and ``warn_unused_ignores`` never trips either way.
    """
    eng: Any = _import_engine_module()
    db_pool: Any = _import_db_pool_module()
    sa_async: Any = _import_sqlalchemy_async()

    # _resolve_database_url / _connect_args_for are module-level helpers in
    # engine.py (not class members); reuse them so the fresh engine matches the
    # app's URL + driver args exactly.
    url = eng._resolve_database_url()
    engine = sa_async.create_async_engine(
        url,
        echo=False,
        pool_pre_ping=True,
        connect_args=eng._connect_args_for(url),
        **db_pool.pool_kwargs(url, "VERIFY_DB", 1, 0),
    )
    factory = sa_async.async_sessionmaker(engine, expire_on_commit=False)
    return engine, factory


def _import_engine_module() -> Any:
    """Lazily import the web-server's DB engine module behind an ``Any`` seam.

    The web-server (``server.*``) is a sibling app not on the backend's import
    path at type-check time; the dynamic import keeps mypy from resolving it (and
    so from needing an ``# type: ignore`` that would be unused where it *is*
    resolvable). Resolves at runtime in the pod.
    """
    import importlib  # noqa: PLC0415 - lazy by design

    return importlib.import_module("server.database.engine")


def _import_db_pool_module() -> Any:
    """Lazily import the web-server's pool settings behind an ``Any`` seam."""
    import importlib  # noqa: PLC0415 - lazy by design

    return importlib.import_module("server.db_pool")


def _import_sqlalchemy_async() -> Any:
    """Lazily import ``sqlalchemy.ext.asyncio`` behind an ``Any`` seam.

    Mirrors :func:`_import_kubernetes_asyncio`: a dynamic import so mypy --strict
    is clean regardless of whether the SQLAlchemy stubs are present in the lint
    env, with no static ``import-not-found`` and no unused-ignore.
    """
    import importlib  # noqa: PLC0415 - lazy by design

    return importlib.import_module("sqlalchemy.ext.asyncio")


async def _record_dispatch(  # noqa: PLR0913 - dispatch coordinates and pre-pack ownership
    job_id: str,
    *,
    spec_dir: Path,
    correlation_key: str | int | None,
    worker_ref: dict[str, Any],
    previous: dict[str, Any] | None,
    previous_workspace: dict[str, Any] | None,
    store: Any = None,
) -> None:
    """Register each owner conditionally and verify both receipts before apply."""
    ref_path = spec_dir / SPEC_WORKER_REF_FILE
    registering = False
    try:
        async with _store_for(store) as (s, _owned):
            await s.enqueue(job_id, correlation_key=correlation_key)
            registering = True
            await s.update_status(
                job_id,
                service_status="queued",
                has_verdict=False,
                worker_ref=worker_ref,
                expected_worker_ref=previous["worker_ref"] if previous else None,
            )
            try:
                await asyncio.to_thread(
                    _record_spec_worker_ref,
                    spec_dir,
                    worker_ref,
                    expected=previous_workspace,
                )
                workspace = await asyncio.to_thread(_read_spec_worker_ref, ref_path)
                queued = await s.get(job_id)
                if (
                    workspace != worker_ref
                    or not queued
                    or queued["worker_ref"] != worker_ref
                    or queued["lifecycle_state"] != "queued"
                ):
                    raise ValueError("verify ownership superseded")
            except Exception:
                reason = (
                    "verify ownership registration failed (failure_kind=environment)"
                )
                if previous_workspace is None and (
                    previous is None or previous["worker_ref"] is None
                ):
                    pending = await _stage_publication(
                        job_id, worker_ref, reason, registration_failure=True
                    )
                    await _finish_orphan_retry(s, pending)
                else:
                    await s.mark_stuck(job_id, reason, expected_worker_ref=worker_ref)
                raise
    except Exception as exc:
        if registering:
            raise
        raise VerifyNotRegisteredError(
            "verify ownership store unavailable (failure_kind=environment)"
        ) from exc


async def _fail_unpacked_dispatch(  # noqa: PLR0913 - dispatch coordinates and ownership snapshot
    job_id: str,
    spec_dir: Path,
    correlation_key: str | int | None,
    store: Any,
    reason: str,
    baseline: tuple[dict[str, Any] | None, dict[str, Any] | None],
    previous: dict[str, Any] | None,
) -> None:
    """Record a pack failure only for the original workspace and durable owner."""
    ref, status = baseline
    expected_ref = ref if ref and ref.get("job_id") == job_id else None
    if (
        not isinstance(status, dict)
        or not isinstance(status.get("status"), str)
        or not status["status"]
        or status["status"] in _SPEC_TERMINAL_STATUSES
        or (ref is not None and not _valid_workspace_ref(ref))
        or (previous["worker_ref"] if previous else None) != expected_ref
        or await asyncio.to_thread(_pack_baseline, spec_dir) != baseline
    ):
        return
    record = {"worker_ref": {"spec_dir": str(spec_dir)}}
    async with _store_for(store) as (s, _owned):
        await s.enqueue(job_id, correlation_key=correlation_key)
        rec = await s.mark_stuck(
            job_id,
            reason,
            expected_worker_ref=expected_ref,
            prior_terminal=previous if is_terminal_record(previous) else None,
        )
        if rec is None:
            return  # The original row became terminal or changed owner.
    await asyncio.to_thread(
        _mark_spec_reaped,
        record,
        reason,
        pack_baseline=baseline,
        phase="verify_workspace_pack_failed",
        verify="not_run",
        failure_kind="environment",
    )


# The spec-workspace copy of the Job coordinates. The durable Postgres row stays
# the source of truth (concurrency-conventions.md §3); this is a read-only echo
# of it for callers that hold a spec dir and nothing else.
SPEC_WORKER_REF_FILE = "worker_ref.json"
_PACKED_COMPLETIONS = ".packed-verify-completions"
_HANDBACK_CLAIMS = ".handback-claims"
# A claim only guards one send, seconds after the run ended; a week is past any use.
_CLAIM_KEEP_SECONDS = 7 * 24 * 3600


def _mark_spec_verifying(spec_dir: Path, ref: dict[str, Any]) -> None:
    def may_mark(status: dict[str, Any]) -> bool:
        if _read_spec_worker_ref(spec_dir / SPEC_WORKER_REF_FILE) != ref:
            raise ValueError("verify ownership changed before Job creation")
        return status.get("status") == "generated"

    write_status_patch(
        spec_dir,
        "verify_dispatch",
        condition=may_mark,
        status="evaluating",
        phase="verify_job_running",
    )


def _read_spec_worker_ref(path: Path) -> dict[str, Any] | None:
    try:
        ref = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(ref, dict):
        raise ValueError("invalid workspace worker reference")
    return ref


def _pack_baseline(
    spec_dir: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    with worker_ref_lock(spec_dir):
        ref = _read_spec_worker_ref(spec_dir / SPEC_WORKER_REF_FILE)
        try:
            status = json.loads((spec_dir / "status.json").read_text())
        except FileNotFoundError:
            status = None
        return ref, status


def _record_spec_worker_ref(
    spec_dir: Path,
    worker_ref: dict[str, Any],
    *,
    expected: dict[str, Any] | None | EllipsisType = ...,
) -> None:
    from agents import verify_workspace as vw  # noqa: PLC0415 - lazy by design

    path = spec_dir / SPEC_WORKER_REF_FILE
    with worker_ref_lock(spec_dir):
        if expected is not ... and _read_spec_worker_ref(path) != expected:
            raise ValueError("workspace ownership changed during registration")
        write_json_atomic(path, worker_ref)
        # A dispatch_id marks a new attempt, and only dispatch writes refs.
        if "dispatch_id" in worker_ref:
            for name in (vw.RESTORED_SENTINEL, vw._RESTORE_ATTEMPTS):
                (spec_dir / name).unlink(missing_ok=True)


# ── Reconcile + reap (control plane, by polling Postgres) ────────────────────


async def reconcile_verify_job(
    job_id: str, *, store: Any = None
) -> dict[str, Any] | None:
    """Read the durable job-state row for ``job_id``.

    The control plane calls this on its reconcile poll: when the row's
    ``lifecycle_state`` is in :data:`TERMINAL_STATES` the verify is done from the
    control plane's perspective (the Job already wrote the verdict + artifacts).
    Returns the record, or ``None`` when the row is absent / the store is down.
    """
    try:
        async with _store_for(store) as (s, _owned):
            rec: dict[str, Any] | None = await s.get(job_id)
            return rec
    except Exception:  # noqa: BLE001
        _log.warning("[verify-dispatch] reconcile read failed for job_id=%s", job_id)
        return None


# Spec-level statuses that already represent a finished verify. A reap must
# never clobber one — the Job's own verdict always wins over the reaper's guess.
# The shared set (#1366): every one of these has already notified CFactory, so a
# reap that rewrote it would also send a second completion event.
_SPEC_TERMINAL_STATUSES = TERMINAL_STATUSES

# A probe_fn predating #1014 returns (exists, active) with no success flag.
_LEGACY_PROBE_ARITY = 2


def is_terminal_record(record: dict[str, Any] | None) -> bool:
    """True when a reconciled record has reached a terminal lifecycle state."""
    if not record:
        return False
    return record.get("lifecycle_state") in TERMINAL_STATES


# The reaper's own row errors: a row carrying one holds no verdict of the Job's.
_REAPED_VANISHED = (
    "verify Job vanished without writing a terminal job-state row (orphaned dispatch)"
)
_REAPED_HANDOFF = (
    "verify Job completed with no verdict row (stage handoff); the row "
    "is closed but the spec is left alone — a successor may own it"
)
_REAPED_NO_VERDICT = (
    "verify Job finished (deadline/backoff) with no verdict — "
    "lanes pending, no verdict (#464)"
)
_REAP_REASONS = (_REAPED_VANISHED, _REAPED_HANDOFF, _REAPED_NO_VERDICT)


async def reap_if_orphaned(  # noqa: PLR0913 - exact attempt and probe outcome
    job_id: str,
    *,
    expected_worker_ref: dict[str, Any],
    job_exists: bool,
    job_active: bool,
    job_succeeded: bool = False,
    store: Any = None,
    data_root: str | None = None,
) -> dict[str, Any] | None:
    """Reaper: mark a vanished / deadline-exceeded verify Job ``stuck`` (#464).

    The control plane (or a periodic reconciler) probes the cluster for the Job
    and passes the result here:
      - ``job_exists=False`` — the Job is gone (GC'd / deleted / never landed)
        but the durable row is still active (queued/running) → the Job died
        without writing a terminal row, so reap it ``stuck``.
      - ``job_exists=True, job_active=False`` — the Job finished (deadline /
        backoffLimit) but, again, left the row active → no verdict was written →
        reap it ``stuck``.
    A row already terminal is left untouched (idempotent — the Job's own write
    wins). Returns the updated record, or ``None`` when no reap was needed / the
    store is unavailable.
    """
    if job_exists and job_active:
        return None  # still running — nothing to reap

    if not job_exists:
        reason = _REAPED_VANISHED
    elif job_succeeded:
        # #1014: a Job that exited 0 finished its stage — typically generation,
        # which then dispatches the evaluate Job. Its row is still active only
        # because the successor has not written one yet, so closing the row is
        # right but calling the SPEC failed is not: observed live, a run was
        # marked failed at 18:28:37, a successor Job started at 18:28:39, and it
        # reached `triaged` normally at 18:42. Note a "is a successor live?"
        # check would not have helped — the successor did not exist yet.
        reason = _REAPED_HANDOFF
    else:
        reason = _REAPED_NO_VERDICT
    try:
        pending = None
        if not job_succeeded and expected_worker_ref.get("spec_dir"):
            pending = await _stage_publication(
                job_id, expected_worker_ref, reason, data_root=data_root
            )
        async with _store_for(store) as (s, _owned):
            rec: dict[str, Any] | None = await s.mark_stuck(
                job_id, reason, expected_worker_ref=expected_worker_ref
            )
            if pending is not None:
                await _finish_orphan_retry(s, pending)
            return rec
    except Exception:  # noqa: BLE001 - keep the reconcile loop running
        _log.warning(
            "[verify-dispatch] reap failed for job_id=%s", job_id, exc_info=True
        )
        return None


_ORPHAN_RETRIES = ".orphan-verify-publications"


async def _stage_publication(
    job_id: str,
    ref: dict[str, Any],
    reason: str,
    *,
    data_root: str | None = None,
    **fields: Any,  # registration_failure | create_rejected + rerun_count
) -> Path:
    receipt = {"job_id": job_id, "worker_ref": ref, "reason": reason, **fields}
    key = uuid5(NAMESPACE_URL, json.dumps(receipt, sort_keys=True))
    path = (
        Path(data_root or _control_plane_data_root()) / _ORPHAN_RETRIES / f"{key}.json"
    )
    await asyncio.to_thread(_stage_orphan_retry, path, receipt)
    return path


def _stage_orphan_retry(path: Path, receipt: dict[str, Any]) -> None:
    """Persist the receipt and its directory entries before the SQL commit."""
    write_json_atomic(path, receipt)
    for entry in (path, path.parent, path.parent.parent):
        fd = os.open(entry, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


async def _finish_orphan_retry(store: Any, path: Path) -> None:
    from agents import verify_workspace as vw  # noqa: PLC0415 - lazy by design

    try:
        pending = json.loads(await asyncio.to_thread(path.read_text))
        rec = await store.get(pending["job_id"])
        if rec and rec["worker_ref"] == pending["worker_ref"]:
            state = rec["lifecycle_state"]
            registration = pending.get("registration_failure") is True
            if state not in TERMINAL_STATES:
                if not registration and pending.get("create_rejected") is not True:
                    return  # The staging replica may still be awaiting its SQL CAS.
                rec = await store.mark_stuck(
                    pending["job_id"],
                    pending["reason"],
                    expected_worker_ref=pending["worker_ref"],
                )
                if rec is None:
                    return  # Re-read the winning transition on the next sweep.
                state = rec["lifecycle_state"]
            if state == "stuck" and rec["error"] == pending["reason"]:
                ref = pending["worker_ref"]
                # A packed Job may have pushed back a result before it was reaped:
                # the restore decides first. A restored final result is not marked,
                # so only that result is announced (#1718, #1897).
                if (
                    ref.get("workspace_uri")
                    and not registration
                    and pending.get("create_rejected") is not True
                    # A replaced attempt is never restored: do not wait for it.
                    and _read_spec_worker_ref(
                        Path(ref["spec_dir"]) / SPEC_WORKER_REF_FILE
                    )
                    == ref
                    and vw.restore_outcome(Path(ref["spec_dir"]), pending["job_id"])
                    is None
                ):
                    return  # the receipt waits for a later tick
                if not await asyncio.to_thread(_holds_restored_result, ref):
                    await asyncio.to_thread(
                        _mark_spec_reaped,
                        rec,
                        pending["reason"],
                        allow_absent=registration,
                        rerun_count=pending.get("rerun_count"),
                    )
        await asyncio.to_thread(path.unlink, missing_ok=True)
    except Exception:  # noqa: BLE001 - retain the receipt on store failures
        _log.warning(
            "[verify-dispatch] orphan publication pending at %s", path, exc_info=True
        )


def _holds_restored_result(ref: dict[str, Any]) -> bool:
    """Whether the spec holds a final result that the restore brought back.

    Both halves count: ``evaluator_failed`` with no restore still gets the mark,
    and so does a restore that brought back no final status.
    """
    from agents import verify_workspace as vw  # noqa: PLC0415 - lazy by design
    from agents.workspace_status import (  # noqa: PLC0415 - event seam
        FINAL_STATUSES,
        read_status,
    )

    spec_dir = Path(ref["spec_dir"])
    return (
        vw.restore_outcome(spec_dir, ref["job_id"]) is True
        and read_status(spec_dir).get("status") in FINAL_STATUSES
    )


def _valid_workspace_ref(ref: dict[str, Any]) -> bool:
    fields = ["job_name", "namespace", "job_id", "spec_dir"]
    if "dispatch_id" in ref:
        fields.append("dispatch_id")
    return ref.get("kind") == "k8s-job" and all(
        isinstance(ref.get(key), str) and ref[key].strip() for key in fields
    )


def _mark_spec_reaped(  # noqa: PLR0913 - exact attempt and publication fields
    record: dict[str, Any],
    reason: str,
    *,
    pack_baseline: tuple[dict[str, Any] | None, dict[str, Any] | None] | None = None,
    allow_absent: bool = False,
    rerun_count: int | None = None,
    phase: str = "verify_job_reaped",
    **extra: Any,
) -> None:
    from agents.workspace_status import (  # noqa: PLC0415 - event seam
        notify_terminal,
        owe_completion,
    )

    ref = record["worker_ref"]
    spec_dir = Path(ref["spec_dir"])
    with worker_ref_lock(spec_dir):
        current = _read_spec_worker_ref(spec_dir / SPEC_WORKER_REF_FILE)
        if pack_baseline is not None:
            if current != pack_baseline[0]:
                return
        elif not (allow_absent and current is None):
            if current is None or not _valid_workspace_ref(current):
                raise ValueError(
                    "missing or ambiguous workspace ownership for orphan publication"
                )
            if current != ref or ref["job_id"] != record.get("job_id"):
                return
        path = spec_dir / "status.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("status"), str)
            or not data["status"]
        ):
            raise ValueError("invalid workspace status for orphan publication")
        if pack_baseline is not None and data != pack_baseline[1]:
            return
        if data["status"] in _SPEC_TERMINAL_STATUSES:
            return
        # A rerun resets the status first and replaces the ref only at dispatch.
        if rerun_count is None:
            rerun_count = ref.get("rerun_count")
        if rerun_count is not None and rerun_count != int(data.get("rerun_count") or 0):
            return
        previous = data["status"]
        data.update(status="failed", phase=phase, reaped_reason=reason, **extra)
        owe_completion(data, previous)
        write_json_atomic(path, data)
    notify_terminal(spec_dir, data)


# ── Control-plane reconcile + reap loop (wired into the app lifespan) ──────────
#
# Mirrors AIFactory build_backend's kubejob reconcile loop (RFC-0016 #671): when
# verifies run as k8s Jobs, the control plane polls Postgres for terminal
# transitions the Jobs wrote (so a missed completion event never strands a
# verify) and reaps vanished / deadline-exceeded Jobs on an interval. The loop is
# started from the web-server lifespan only when verify_exec_mode() == kubejob.


def _is_k8s_job_ref(record: dict[str, Any]) -> bool:
    """True when a durable row points at a dispatched verify k8s Job."""
    ref = record.get("worker_ref") or {}
    return isinstance(ref, dict) and ref.get("kind") == "k8s-job"


#: A Job that finished is deleted by ``ttlSecondsAfterFinished``, so 404 is the
#: normal end state of one that ran -- an ANSWER, not a probe gap.
_HTTP_NOT_FOUND = 404
_HTTP_CONFLICT = 409


async def _probe_job(
    namespace: str,
    job_name: str,
    *,
    probe_fn: Any = None,
    expected_job_id: str | None = None,
    expected_dispatch_id: str | None = None,
) -> tuple[bool, bool, bool]:
    """Return ``(job_exists, job_active, job_succeeded)``. Fail-safe.

    A present Job remains active until a succeeded pod or a True Complete/Failed
    condition proves it finished; an unset ``status.active`` is not evidence.
    ``job_succeeded`` matters because ``active=False`` alone conflates two
    opposite outcomes: a Job killed at its deadline, and a Job that finished its
    stage cleanly and dispatched the next one. Reaping treated both as death and
    failed live runs (#1014).

    Defaults to a lazy in-cluster ``read_namespaced_job`` probe; injectable for
    tests. A ``probe_fn`` may return the 2-tuple this used to have — it is read
    as "succeeded unknown", which preserves the old behaviour for existing
    callers rather than silently claiming success.

    On any probe error the Job is reported active so a transient API blip never
    reaps a live verify.
    """
    if probe_fn is not None:
        result = await probe_fn(namespace, job_name)
        if len(result) == _LEGACY_PROBE_ARITY:
            return result[0], result[1], False
        exists, active, succeeded = result
        return exists, active, succeeded
    try:
        api, batch = await _k8s_batch()
        try:
            job = await batch.read_namespaced_job(job_name, namespace)
        finally:
            await api.close()
    except Exception as exc:  # noqa: BLE001 - a probe gap must not reap a live verify
        # A 404 is an ANSWER, not a gap. `ttlSecondsAfterFinished` (300s) deletes
        # a finished Job, so "not found" is the normal end state of one that ran
        # and went away -- and it is the exact case reap_if_orphaned exists for.
        #
        # Folding it into the blanket except made that branch UNREACHABLE from
        # production: every 404 returned (exists, active), so a Job that died
        # without writing a terminal row (OOM, an unhandled raise before
        # _record_terminal) read as "still running" forever once GC'd, and the
        # liveness sweep -- which calls this same probe for its second signal --
        # reported it alive at every sweep. Its tests only ever injected a
        # probe_fn returning (False, False), so they proved nothing about this
        # path.
        #
        # Everything else still fails toward alive: an API outage, a permission
        # error or a timeout must not reap a running verify.
        if getattr(exc, "status", None) == _HTTP_NOT_FOUND:
            _log.info(
                "[verify-dispatch] job %s/%s not found (finished and GC'd)",
                namespace,
                job_name,
            )
            return False, False, False
        _log.debug(
            "[verify-dispatch] job probe failed for %s/%s (treating as active)",
            namespace,
            job_name,
            exc_info=True,
        )
        return True, True, False
    annotations = getattr(getattr(job, "metadata", None), "annotations", None) or {}
    if expected_job_id is not None and (
        job_dispatch.job_owner(job) != expected_job_id
        or annotations.get(_ATTEMPT_ANNOTATION) != expected_dispatch_id
    ):
        _log.warning(
            "[verify-dispatch] job ownership mismatch for suffix %s (leaving row active)",
            _short(expected_job_id),
        )
        return True, True, False
    st = getattr(job, "status", None)
    succeeded = (getattr(st, "succeeded", None) or 0) > 0 or _has_condition(
        job, "Complete"
    )
    failed = _has_condition(job, "Failed")
    active = not (succeeded or failed)
    return True, active, succeeded


async def restore_packed_workspaces_once(
    store: Any, data_root: str, *, publish_completion: bool = False
) -> int:
    """Restore every finished packed verify's workspace onto the PVC (#1160).

    A second pass beside the reconcile loop rather than inside it: the loop walks
    ``recover_in_flight`` — ACTIVE rows only — and a packed Job writes its own
    terminal row, so the loop never sees the row again once there is something to
    restore. This walks the spec dirs instead (the liveness sweep's walk), keyed on
    the ``workspace_uri`` dispatch recorded in ``worker_ref.json``: never inferred
    from the current toggle. Returns how many were restored. Never raises, and one
    bad spec never stops the rest.
    """
    webhook = bool((os.environ.get("TFACTORY_COMPLETION_WEBHOOK") or "").strip())
    # Every restored result takes this durable path, relay on or off: the Job has
    # no webhook, so nothing else would send it (#1718, #1897).
    restored = (
        await asyncio.to_thread(_retry_packed_completions, Path(data_root))
        if webhook
        else 0
    )
    # Not tied to the webhook: the restore pass below makes claims without one (#1942).
    await asyncio.to_thread(_prune_handback_claims, Path(data_root))
    # The walk is filesystem I/O; keep it off the event loop, like the restore.
    for spec_dir, ref in await asyncio.to_thread(_undecided_packed_specs, data_root):
        job_id = ref["job_id"]
        try:
            record = await store.get(job_id)
            if record is None or not is_terminal_record(record):
                continue  # still running: its push-back has not happened yet
            durable_ref = record.get("worker_ref")
            if (
                not isinstance(durable_ref, dict)
                or ("dispatch_id" in ref and durable_ref != ref)
                or durable_ref.get("dispatch_id") != ref.get("dispatch_id")
                or ref.get("spec_dir") != str(spec_dir)
                or durable_ref.get("spec_dir") != ref["spec_dir"]
                or durable_ref.get("workspace_uri") != ref["workspace_uri"]
            ):
                _log.warning(
                    "[verify-dispatch] durable worker ownership mismatch for "
                    "job_id=%s spec_dir=%s; workspace restore remains pending",
                    job_id,
                    spec_dir,
                )
                continue
            # A reaped row says nothing about the result the Job pushed back.
            reaped = record.get("error") in _REAP_REASONS
            ok = await asyncio.to_thread(
                _restore_current_packed_spec,
                spec_dir,
                ref,
                data_root,
                publish=webhook,
                keep_unfinished=not (publish_completion or reaped),
                job_succeeded=record["lifecycle_state"] == "done" or reaped,
            )
            restored += bool(ok)
            if ok:
                await asyncio.to_thread(_hand_back, spec_dir, ref, data_root)
        except Exception:  # noqa: BLE001 - a bad spec must not stop the sweep
            _log.warning(
                "[verify-dispatch] workspace restore skipped for %s",
                spec_dir,
                exc_info=True,
            )
    if webhook and not publish_completion:
        # No relay loop runs: each pass sends what is due, so a refused send is retried.
        # shortcut: a serial drain inside the tick; while the webhook is down each due
        # entry can hold it for the send timeout. Run it apart if reaping lags.
        await asyncio.to_thread(completion_outbox.relay_once)
    return restored


def _restore_current_packed_spec(  # noqa: PLR0913 - keyword-only restore options
    spec_dir: Path,
    ref: dict[str, Any],
    data_root: str,
    *,
    publish: bool,
    job_succeeded: bool,
    keep_unfinished: bool = False,
) -> bool | None:
    from agents import verify_workspace as vw  # noqa: PLC0415 - lazy by design

    job_id = ref["job_id"]
    name = f"/tfactory/verify-jobs/{job_id}"
    # The pending file is named by job alone, so one written before #1823 is found.
    pending_id = str(uuid5(NAMESPACE_URL, name))
    event_id = pending_id
    if dispatch_id := ref.get("dispatch_id"):
        event_id = str(uuid5(NAMESPACE_URL, f"{name}/{dispatch_id}"))
    root = Path(data_root)
    retry = (
        root / _PACKED_COMPLETIONS / spec_dir.relative_to(root) / f"{pending_id}.json"
    )
    if retry.exists():
        return None  # evidence was copied; the publication sweep owns the retry
    return vw.restore_spec_from_workspace(
        spec_dir=spec_dir,
        project_dir=Path(ref.get("project_dir") or spec_dir / ".worktree"),
        job_id=job_id,
        uri=ref["workspace_uri"],
        data_root=data_root,
        expected_ref=ref,
        retry=retry,
        stage_completion=partial(
            _stage_packed_completion,
            retry=retry,
            event_id=event_id,
            ref=ref,
            job_id=job_id,
            job_succeeded=job_succeeded,
        )
        if publish
        else None,
        keep_unfinished=keep_unfinished,
        job_succeeded=job_succeeded,
    )


def _stage_packed_completion(  # noqa: PLR0913 - archive evidence + retry coordinates
    src: Path,
    status: dict[str, Any],
    *,
    retry: Path,
    event_id: str,
    ref: dict[str, Any],
    job_id: str,
    job_succeeded: bool,
) -> Callable[[int], Callable[[], bool]] | None:
    """Build the event now; the returned call makes it durable after the copy."""
    from agents import triager  # noqa: PLC0415 - packed path only

    envelope = triager.build_archived_completion(
        src,
        status,
        event_id=event_id,
        job_succeeded=job_succeeded,
        identity_spec_dir=Path(ref["spec_dir"]),
    )
    if envelope is None:
        return None

    def save(copied: int) -> Callable[[], bool]:
        pending = {
            "job_id": job_id,
            "worker_ref": ref,
            "files": copied,
            "event": envelope,
        }
        write_json_atomic(retry, pending)
        return partial(
            _deliver_packed_completion, retry, Path(ref["spec_dir"]), pending
        )

    return save


def _deliver_packed_completion(
    path: Path, spec_dir: Path, pending: dict[str, Any]
) -> bool:
    from agents import verify_workspace as vw  # noqa: PLC0415 - packed only

    job_id = pending["job_id"]
    restored = False
    try:
        with worker_ref_lock(spec_dir):
            if json.loads(path.read_text()) != pending:
                return False
            ref = _read_spec_worker_ref(spec_dir / SPEC_WORKER_REF_FILE)
            # Writers mark a newer result under this lock, so none can slip in
            # between. A newer packed result has no mark, but its own worker ref.
            if ref in (None, pending.get("worker_ref")) and not (
                completion_outbox.replaced(spec_dir, pending["event"])
            ):
                if ref is not None:
                    completion_outbox.discard_superseded(pending["event"])
                completion_outbox.enqueue(pending["event"], if_absent=True)
            if (
                ref is not None
                and ref == pending.get("worker_ref")
                and ref.get("job_id") == job_id
                and vw.restore_outcome(spec_dir, job_id) is None
            ):
                vw._write_sentinel(
                    spec_dir, job_id=job_id, restored=True, files=pending["files"]
                )
                restored = True
            path.unlink()
    except FileNotFoundError:
        if (
            not spec_dir.exists()
            and path.exists()
            and json.loads(path.read_text()) == pending
        ):
            completion_outbox.enqueue(pending["event"], if_absent=True)
            path.unlink(missing_ok=True)
    return restored


def _hand_back(spec_dir: Path, ref: dict[str, Any], data_root: str) -> None:
    """Hand a just-restored result back to AIFactory, if sending is on (#1906).

    shortcut: one POST at a time inside the tick (30 s timeout each); run it
    apart if reaping lags.
    """
    try:
        from agents.handback.trigger import (  # noqa: PLC0415 - heavy imports
            handback_restored,
        )

        name = f"{ref['job_id']}/{ref.get('dispatch_id')}"
        claim = Path(data_root) / _HANDBACK_CLAIMS / str(uuid5(NAMESPACE_URL, name))
        handback_restored(spec_dir, claim)
    except Exception:  # noqa: BLE001 - a hand-back must not stop the sweep
        _log.warning(
            "[verify-dispatch] hand-back skipped for %s", spec_dir, exc_info=True
        )


def _prune_handback_claims(data_root: Path) -> None:
    """Remove hand-back claims older than the keep time (#1942). No link is followed."""
    root = data_root / _HANDBACK_CLAIMS
    if root.is_symlink():
        return
    cutoff = _wall_time() - _CLAIM_KEEP_SECONDS
    for path in root.glob("*"):
        try:
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                path.unlink()
        except OSError:  # gone, or its age cannot be read: it stays
            continue


def _retry_packed_completions(data_root: Path) -> int:
    retry_root = data_root / _PACKED_COMPLETIONS
    restored = 0
    for path in retry_root.glob("workspaces/*/specs/*/*.json"):
        spec_dir = data_root / path.relative_to(retry_root).parent
        try:
            pending = json.loads(path.read_text())
            if _deliver_packed_completion(path, spec_dir, pending):
                restored += 1
                _hand_back(spec_dir, pending["worker_ref"], str(data_root))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, KeyError):
            _log.warning(
                "[verify-dispatch] completion retry failed for %s",
                spec_dir,
                exc_info=True,
            )
    return restored


def _undecided_packed_specs(data_root: str) -> list[tuple[Path, dict[str, Any]]]:
    """(spec_dir, worker_ref) for packed dispatches whose restore is not decided.

    Co-mounted dispatches carry no ``workspace_uri`` (the Job wrote the PVC
    directly); a spec whose sentinel names this job is already decided.
    """
    from agents import verify_workspace as vw  # noqa: PLC0415 - lazy by design

    out: list[tuple[Path, dict[str, Any]]] = []
    for ref_path in sorted(
        Path(data_root).glob(f"workspaces/*/specs/*/{SPEC_WORKER_REF_FILE}")
    ):
        try:
            ref = json.loads(ref_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(ref, dict)
            or not ref.get("workspace_uri")
            or not ref.get("job_id")
        ):
            continue
        if vw.restore_outcome(ref_path.parent, ref["job_id"]) is None:
            out.append((ref_path.parent, ref))
    return out


def _control_plane_data_root() -> str:
    """The data root the packs were made against (the sandbox's, as at dispatch)."""
    from agents.nix_env import nix_runner_from_env  # noqa: PLC0415 - lazy by design

    return str(getattr(nix_runner_from_env(), "data_root", _DEFAULT_DATA_ROOT))


async def reconcile_and_reap_once(
    *,
    store: Any = None,
    probe_fn: Any = None,
    data_root: str | None = None,
    publish_completion: bool = False,
) -> int:
    """One reconcile + reap pass over active verify k8s-Job rows. Never raises.

    Lists the durable active (queued/running) verify rows, and for each one that
    points at a dispatched k8s Job: reconciles (a terminal row the Job wrote is
    left as-is) and reaps an orphan (Job vanished / finished with no verdict).
    Returns the number of rows reaped ``stuck`` (for observability / tests).
    """
    reaped = 0
    try:
        async with _store_for(store) as (s, _owned):
            root = data_root or _control_plane_data_root()
            retries = Path(root) / _ORPHAN_RETRIES
            for path in await asyncio.to_thread(lambda: list(retries.glob("*.json"))):
                await _finish_orphan_retry(s, path)
            rows = await s.recover_in_flight()
            for rec in rows:
                if not _is_k8s_job_ref(rec):
                    continue
                job_id = rec.get("job_id")
                if not job_id:
                    continue
                ref = rec.get("worker_ref") or {}
                namespace = ref.get("namespace")
                job_name = ref.get("job_name")
                if not job_name or ref.get("job_id", job_id) != job_id:
                    continue
                if not namespace and "dispatch_id" in ref:
                    continue
                # Reconcile first: a terminal row the Job already wrote wins.
                if is_terminal_record(await reconcile_verify_job(job_id, store=s)):
                    continue
                exists, active, succeeded = await _probe_job(
                    namespace or "factory",
                    job_name,
                    probe_fn=probe_fn,
                    expected_job_id=job_id,
                    expected_dispatch_id=ref.get("dispatch_id"),
                )
                if not exists and not namespace:
                    continue  # A default-namespace 404 cannot locate a legacy Job.
                pending_until = ref.get("create_pending_until")
                if (
                    not exists
                    and isinstance(pending_until, (int, float))
                    and _wall_time() < pending_until
                ):
                    continue
                reaped_rec = await reap_if_orphaned(
                    job_id,
                    expected_worker_ref=ref,
                    job_exists=exists,
                    job_active=active,
                    job_succeeded=succeeded,
                    data_root=root,
                    store=s,
                )
                if reaped_rec is not None:
                    reaped += 1
            # After reconcile/reap, so a Job reaped `stuck` this tick is terminal.
            await restore_packed_workspaces_once(
                s,
                root,
                publish_completion=publish_completion,
            )
    except Exception:  # noqa: BLE001 - a bad tick must not crash the loop
        _log.warning("[verify-dispatch] reconcile/reap tick failed", exc_info=True)
    return reaped


async def reconcile_and_reap_loop(
    *,
    stop: asyncio.Event,
    interval_seconds: float = 15.0,
    probe_fn: Any = None,
    publish_completion: bool = False,
) -> None:
    """Periodic reconcile-by-poll + reaper for k8s-Job verifies (mirrors #671).

    Started from the web-server lifespan only when verify_exec_mode() == kubejob.
    Each tick reconciles terminal transitions the Jobs wrote and reaps vanished
    Jobs, so a missed completion event never strands a verify. Never raises — a
    bad tick is logged and the loop continues.
    """
    _log.info(
        "[verify-dispatch] reconcile loop started (interval=%.0fs)", interval_seconds
    )
    while not stop.is_set():
        await reconcile_and_reap_once(
            probe_fn=probe_fn, publish_completion=publish_completion
        )
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
    _log.info("[verify-dispatch] reconcile loop stopped")

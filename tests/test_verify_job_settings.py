"""#1909: a documented TFACTORY_ setting read in verify-Job code reaches the Job.

"Read in Job code" means: the name is a string literal in a module that
``agents.verify_pipeline`` imports, directly or indirectly (lazy imports count).
A new one must be forwarded by ``build_verify_job_manifest`` or listed in
``NOT_FORWARDED`` with the reason.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from pathlib import Path

import pytest
from agents.verify_dispatch import VerifyJobConfig, build_verify_job_manifest

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "apps" / "backend"

_CONTROL_PLANE = "its code runs on the control plane, not in the Job"
_BUILDS_JOB = "used by the control plane to build the Job"
_COMPLETION = "the control plane sends the completion from the restored result (#1897)"
_LOST = "writes outside the spec workspace, so the output would be lost with the Job"
_DOCS = "docs emission does not run in Jobs yet: not wired, local copy would be lost"
# Follow-up: give the VAL-3 target the workspace and a time budget, then forward.
_VAL3 = "the target gets no workspace and no time budget inside the Job yet"

NOT_FORWARDED = {
    "TFACTORY_AIFACTORY_API_URL": _CONTROL_PLANE,
    "TFACTORY_AIFACTORY_ROOT": _CONTROL_PLANE,
    "TFACTORY_API_URL": _CONTROL_PLANE,
    "TFACTORY_AUTO_EVALUATE": "the Job pipeline sets it to 0 itself",
    "TFACTORY_AUTO_GENERATE": _CONTROL_PLANE,
    "TFACTORY_AUTO_PLAN": _CONTROL_PLANE,
    "TFACTORY_AUTO_TRIAGE": "the Job pipeline sets it to 0 itself",
    "TFACTORY_COMPLETION_OUTBOX": _COMPLETION,
    "TFACTORY_COMPLETION_OUTBOX_BACKOFF_BASE": _COMPLETION,
    "TFACTORY_COMPLETION_OUTBOX_BACKOFF_CAP": _COMPLETION,
    "TFACTORY_COMPLETION_OUTBOX_MAX_ATTEMPTS": _COMPLETION,
    "TFACTORY_COMPLETION_WEBHOOK": _COMPLETION,
    "TFACTORY_COMPLETION_WEBHOOK_TIMEOUT": _COMPLETION,
    "TFACTORY_DATA_ROOT": "a control-plane path; a packed Job does not get it (#1391)",
    "TFACTORY_DEPLOY_DRYRUN_SA": "held: the dry run rejects valid manifests of common layouts (#2015)",
    "TFACTORY_DOCS_BACKSTAGE": _DOCS,
    "TFACTORY_DOCS_CONFLUENCE": _DOCS,
    "TFACTORY_DOCS_DIR": _DOCS,
    "TFACTORY_DOCS_EMIT": _DOCS,
    "TFACTORY_DOCS_GIT_WRITE": _DOCS,
    "TFACTORY_HANDBACK_MAX_CYCLES": _CONTROL_PLANE,
    "TFACTORY_HANDBACK_SEND": "the control plane sends after restore (#1906)",
    "TFACTORY_IMAGE": _BUILDS_JOB,
    "TFACTORY_MODEL_GATEWAY_TOKEN": "reaches the Job as OPENAI_COMPATIBLE_API_KEY",
    "TFACTORY_MODEL_GATEWAY_URL": "reaches the Job as OPENAI_COMPATIBLE_BASE_URL",
    "TFACTORY_PORTAL_PORT": _CONTROL_PLANE,
    "TFACTORY_REVIEW_LANE": _CONTROL_PLANE,
    "TFACTORY_SELF_API_URL": _CONTROL_PLANE,
    "TFACTORY_STALL_DEADLINE_SECONDS": _CONTROL_PLANE,
    "TFACTORY_TARGET_URL": "set by TFactory for the test run",
    "TFACTORY_TRIAGER_GIT_SIGN": "the Job has no signing key; signing would fail",
    "TFACTORY_TRIAGER_HARVEST_GLOBAL": _LOST,
    "TFACTORY_VAL3_CLOUD": _VAL3,
    "TFACTORY_VAL3_K8S_JOB": _VAL3,
    "TFACTORY_VAL3_K8S_JOB_IMAGE": _VAL3,
    "TFACTORY_VAL3_LOCAL_VM": _VAL3,
    "TFACTORY_VAL3_TARGET_IS_PROD": _VAL3,
    "TFACTORY_VERIFY_CLI_CREDS_SECRET": _BUILDS_JOB,
    "TFACTORY_VERIFY_EXEC": _BUILDS_JOB,
    "TFACTORY_VERIFY_IMAGE": _BUILDS_JOB,
    "TFACTORY_VERIFY_OAUTH_SECRET_KEY": _BUILDS_JOB,
    "TFACTORY_VERIFY_OAUTH_SECRET_NAME": _BUILDS_JOB,
    "TFACTORY_VERIFY_PROVIDER_SECRET_NAME": _BUILDS_JOB,
    "TFACTORY_WORKSPACE_ROOT": "a control-plane path; the Job sets WORKSPACE_ROOT",
}

_SECRETS = ("TFACTORY_BACKSTAGE_TOKEN", "TFACTORY_STAGE_EVENT_WEBHOOK")


def _module_file(name: str) -> Path | None:
    path = _BACKEND / name.replace(".", "/")
    for candidate in (path.with_suffix(".py"), path / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _names_read_in_job() -> set[str]:
    """TFACTORY_ literals in the import closure of the Job's entrypoint."""
    names: set[str] = set()
    seen: set[Path] = set()
    todo = ["agents.verify_pipeline"]
    while todo:
        parts = todo.pop().split(".")
        for end in range(1, len(parts) + 1):
            path = _module_file(".".join(parts[:end]))
            if path is None or path in seen:
                continue
            seen.add(path)
            package = list(path.relative_to(_BACKEND).parts[:-1])
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    todo += [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = (
                        package[: len(package) - node.level + 1] if node.level else []
                    )
                    module = ".".join(base + ([node.module] if node.module else []))
                    todo += [module] + [f"{module}.{a.name}" for a in node.names]
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if re.fullmatch(r"TFACTORY_[A-Z0-9_]+", node.value):
                        names.add(node.value)
    return names


def _documented() -> set[str]:
    doc = (_ROOT / "docs" / "environment-reference.md").read_text(encoding="utf-8")
    return set(re.findall(r"^\| `(TFACTORY_[A-Z0-9_]+)`", doc, re.MULTILINE))


def _job_env(monkeypatch: pytest.MonkeyPatch, names: Iterable[str]) -> dict[str, dict]:
    for name in names:
        monkeypatch.setenv(name, "1")
    manifest = build_verify_job_manifest(
        VerifyJobConfig(
            job_id="proj:1909",
            image="img",
            spec_subpath="workspaces/p/specs/1",
            project_subpath="workspaces/p",
            workspace_uri="s3://b/k",
        )
    )
    spec = manifest["spec"]["template"]["spec"]
    return {e["name"]: e for e in spec["containers"][0]["env"]}


def test_documented_job_settings_are_forwarded_or_explained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _documented() & _names_read_in_job()
    assert "TFACTORY_VERDICT_VOTES" in settings  # guards the two scans
    for name in settings:
        monkeypatch.delenv(name, raising=False)
    assert not (settings - set(NOT_FORWARDED)) & set(_job_env(monkeypatch, ()))
    env = _job_env(monkeypatch, settings)
    forwarded = settings & set(env)
    plain = forwarded - set(_SECRETS)
    assert {env[name]["value"] for name in plain} == {"1"}

    missing = sorted(settings - forwarded - set(NOT_FORWARDED))
    assert not missing, f"forward these or add a reason: {missing}"
    stale = sorted(set(NOT_FORWARDED) - (settings - forwarded))
    assert not stale, f"stale NOT_FORWARDED entries: {stale}"


def test_secret_settings_use_the_provider_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", "provider")
    env = _job_env(monkeypatch, _SECRETS)

    for name in _SECRETS:
        ref = env[name]["valueFrom"]["secretKeyRef"]
        assert ref == {
            "name": "provider",
            "key": name.lower().replace("_", "-"),
            "optional": True,
        }
        assert "value" not in env[name]


def test_secret_settings_are_left_out_without_a_provider_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", raising=False)
    assert not set(_SECRETS) & set(_job_env(monkeypatch, _SECRETS))

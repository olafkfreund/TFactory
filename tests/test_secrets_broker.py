#!/usr/bin/env python3
"""
CredentialBroker tests (epic #62, issue #65): ref resolution + egress gating,
cloud resolution (backend-fetch head + ambient fallback), ephemeral file
materialisation (0600 + wiped on close).
"""

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent / "apps" / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


@pytest.fixture
def cloud_config(monkeypatch, tmp_path):
    """Write a temp ~/.tfactory/credentials.json and point the broker at it."""
    import tfactory_secrets.broker as broker

    def _write(mapping: dict, credentials: dict | None = None):
        cfg = tmp_path / "credentials.json"
        cfg.write_text(json.dumps({"cloud": mapping, "credentials": credentials or {}}))
        cfg.chmod(0o600)
        monkeypatch.setattr(broker, "CREDENTIALS_CONFIG_PATH", cfg)
        broker.reset_config_cache()
        return cfg

    yield _write
    broker.reset_config_cache()


# ── resolve_ref + egress gate ───────────────────────────────────────────────


def test_resolve_ref_local_backend_always_allowed(monkeypatch):
    from tfactory_secrets.broker import CredentialBroker

    monkeypatch.setenv("BROKER_LOCAL_SECRET", "hello")
    with CredentialBroker(egress_allowed=False) as b:  # egress OFF
        val = b.resolve_ref("env:BROKER_LOCAL_SECRET")
    assert val.value == "hello"  # env is LOCAL -> no egress needed


def test_resolve_ref_nonlocal_blocked_when_egress_off(monkeypatch):
    import tfactory_secrets.factory as factory
    from tfactory_secrets import EgressClass, SecretsError, SecretValue
    from tfactory_secrets.broker import CredentialBroker

    class FakeCloud:
        def egress_class(self):
            return EgressClass.MANAGED_CLOUD

        def resolve(self, ref):
            return SecretValue(value="v", backend="fake", ref=ref.raw)

    monkeypatch.setattr(factory, "get_secrets_backend", lambda name, **k: FakeCloud())

    with CredentialBroker(egress_allowed=False) as b:
        with pytest.raises(SecretsError, match="egress is not enabled"):
            b.resolve_ref("vault:secret/data/x#token")

    with CredentialBroker(egress_allowed=True) as b:  # egress ON -> allowed
        assert b.resolve_ref("vault:secret/data/x#token").value == "v"


# ── resolve_cloud ───────────────────────────────────────────────────────────


def test_resolve_cloud_disabled_by_default():
    from tfactory_secrets.broker import CredentialBroker

    with CredentialBroker(egress_allowed=False) as b:
        status = b.resolve_cloud("gcp")
    assert not status.available and status.source == "egress-disabled"


def test_resolve_cloud_unknown_provider():
    from tfactory_secrets.broker import CredentialBroker

    with CredentialBroker(egress_allowed=True) as b:
        assert not b.resolve_cloud("digitalocean").available


def test_resolve_cloud_materialises_file_cred(monkeypatch, cloud_config, tmp_path):
    from tfactory_secrets.broker import CredentialBroker

    monkeypatch.setenv("FAKE_GCP_JSON", '{"type":"service_account","x":1}')
    cloud_config(
        {
            "gcp": {
                "ref": "env:FAKE_GCP_JSON",
                "as": "GOOGLE_APPLICATION_CREDENTIALS",
                "kind": "file",
            },
        }
    )

    b = CredentialBroker(spec_dir=tmp_path, egress_allowed=True)
    status = b.resolve_cloud("gcp")
    assert status.available
    cred_path = Path(status.env_vars["GOOGLE_APPLICATION_CREDENTIALS"])
    assert cred_path.is_file()
    assert json.loads(cred_path.read_text())["type"] == "service_account"
    # 0600
    assert stat.S_IMODE(cred_path.stat().st_mode) == 0o600

    b.close()
    assert not cred_path.exists()  # wiped


def test_resolve_cloud_env_kind(monkeypatch, cloud_config, tmp_path):
    from tfactory_secrets.broker import CredentialBroker

    monkeypatch.setenv("STAGING_TOKEN", "tok-123")
    cloud_config({"aws": {"ref": "env:STAGING_TOKEN", "as": "AWS_SESSION_TOKEN"}})

    with CredentialBroker(spec_dir=tmp_path, egress_allowed=True) as b:
        status = b.resolve_cloud("aws")
        assert status.available
        assert status.env_vars["AWS_SESSION_TOKEN"] == "tok-123"
        assert b.materialised_env()["AWS_SESSION_TOKEN"] == "tok-123"


def test_resolve_cloud_falls_back_to_ambient(monkeypatch, cloud_config, tmp_path):
    """No backend ref configured -> defer to core.mcp_credentials."""
    import core.mcp_credentials as mc
    from core.mcp_credentials import CredentialStatus
    from tfactory_secrets.broker import CredentialBroker

    cloud_config({})  # empty
    monkeypatch.setattr(
        mc,
        "get_credential_status",
        lambda p: CredentialStatus(True, "ambient:test", {"X": "1"}),
    )
    with CredentialBroker(spec_dir=tmp_path, egress_allowed=True) as b:
        status = b.resolve_cloud("kubernetes")
    assert status.available and status.source == "ambient:test"


def test_backend_ref_failure_falls_back(monkeypatch, cloud_config, tmp_path):
    """A broken backend ref must not crash resolve_cloud — fall back to ambient."""
    import core.mcp_credentials as mc
    from core.mcp_credentials import CredentialStatus
    from tfactory_secrets.broker import CredentialBroker

    # ref points at an unset env var -> SecretNotFoundError inside resolve_ref.
    monkeypatch.delenv("MISSING_REF_VAR", raising=False)
    cloud_config({"azure": {"ref": "env:MISSING_REF_VAR", "as": "AZURE_TOKEN"}})
    monkeypatch.setattr(
        mc,
        "get_credential_status",
        lambda p: CredentialStatus(True, "ambient:fallback"),
    )
    with CredentialBroker(spec_dir=tmp_path, egress_allowed=True) as b:
        status = b.resolve_cloud("azure")
    assert status.available and status.source == "ambient:fallback"


# ── materialise + wipe ──────────────────────────────────────────────────────


def test_materialise_file_mode_and_wipe(tmp_path):
    from tfactory_secrets.broker import CredentialBroker

    b = CredentialBroker(spec_dir=tmp_path, egress_allowed=True)
    p = b.materialise_file("kubeconfig", "apiVersion: v1\n")
    assert p.is_file() and stat.S_IMODE(p.stat().st_mode) == 0o600
    assert p.read_text().startswith("apiVersion")
    b.close()
    assert not p.exists()


def test_inject_task_credentials_noop_by_default(monkeypatch, cloud_config, tmp_path):
    from tfactory_secrets.broker import inject_task_credentials

    monkeypatch.delenv("TFACTORY_CI_NATIVE_LANE", raising=False)
    monkeypatch.delenv("TFACTORY_EGRESS_ENABLED", raising=False)
    monkeypatch.setenv("TK2", "v")
    cloud_config({"aws": {"ref": "env:TK2", "as": "AWS_SESSION_TOKEN"}})
    env = {"A": "1"}
    out = inject_task_credentials(env, spec_dir=tmp_path)
    assert out == {"A": "1"}  # egress off -> nothing injected


def test_inject_task_credentials_when_enabled(monkeypatch, cloud_config, tmp_path):
    from tfactory_secrets.broker import inject_task_credentials

    monkeypatch.delenv("TFACTORY_CI_NATIVE_LANE", raising=False)
    monkeypatch.setenv("TFACTORY_EGRESS_ENABLED", "1")
    monkeypatch.setenv("TK3", "tok")
    cloud_config({"aws": {"ref": "env:TK3", "as": "AWS_SESSION_TOKEN"}})
    env: dict[str, str] = {}
    inject_task_credentials(env, spec_dir=tmp_path)
    assert env["AWS_SESSION_TOKEN"] == "tok"


def test_inject_task_credentials_never_raises(monkeypatch, tmp_path):
    from tfactory_secrets.broker import inject_task_credentials

    monkeypatch.delenv("TFACTORY_CI_NATIVE_LANE", raising=False)
    monkeypatch.setenv("TFACTORY_EGRESS_ENABLED", "true")
    # No config file at all -> ambient fallback may run; must not raise.
    env: dict[str, str] = {}
    assert inject_task_credentials(env, spec_dir=tmp_path) is env


# ── the Jobs-lane credential policy covers the agent environment (#1826) ────


@pytest.fixture
def policy(monkeypatch, tmp_path):
    """Egress on, lane flag unset; yields the policy setter for ``tmp_path``."""
    from tools.runners.sandbox_credentials import set_jobs_lane_policy

    monkeypatch.setenv("TFACTORY_EGRESS_ENABLED", "1")
    monkeypatch.delenv("TFACTORY_CI_NATIVE_LANE", raising=False)
    for name in ("OK", "NO", "PROJ_OK", "PROJ_NO", "CLOUD"):
        monkeypatch.setenv(f"BROKER_{name}", f"fake-{name.lower()}")
    yield lambda refs: set_jobs_lane_policy(tmp_path, refs)
    set_jobs_lane_policy(tmp_path, None)


def _entry(name: str) -> dict:
    return {"ref": f"env:BROKER_{name}", "as": f"AGENT_{name}"}


_CLOUD = {"aws": {"ref": "env:BROKER_CLOUD", "as": "AWS_SESSION_TOKEN"}}


def _inject(spec_dir, project_dir=None) -> dict:
    from tfactory_secrets.broker import inject_task_credentials

    return inject_task_credentials({}, project_dir, spec_dir)


def _evaluate(spec_dir, body):
    """Run ``body`` as an evaluation of ``spec_dir``."""
    from tools.runners.sandbox_credentials import jobs_lane_evaluation

    @jobs_lane_evaluation
    async def run(_spec_dir):
        return await body()

    return run(spec_dir)


def _spy_resolvers(monkeypatch) -> tuple[list, list]:
    from tfactory_secrets.broker import CredentialBroker

    refs: list[str] = []
    providers: list[str] = []
    real_ref, real_cloud = CredentialBroker.resolve_ref, CredentialBroker.resolve_cloud

    def resolve_ref(self, ref):
        refs.append(ref)
        return real_ref(self, ref)

    def resolve_cloud(self, provider):
        providers.append(provider)
        return real_cloud(self, provider)

    monkeypatch.setattr(CredentialBroker, "resolve_ref", resolve_ref)
    monkeypatch.setattr(CredentialBroker, "resolve_cloud", resolve_cloud)
    return refs, providers


def test_inject_task_credentials_withholds_denied_ref(
    monkeypatch, cloud_config, policy, tmp_path
):
    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    cloud_config(_CLOUD, {"ok": _entry("OK"), "no": _entry("NO")})
    (tmp_path / ".tfactory.yml").write_text(
        json.dumps(  # JSON is valid YAML
            {
                "version": 1,
                "targets": [],
                "egress": {"enabled": True},
                "credentials": {
                    "proj_ok": _entry("PROJ_OK"),
                    "proj_no": _entry("PROJ_NO"),
                },
            }
        )
    )
    refs, providers = _spy_resolvers(monkeypatch)

    async def body():
        policy({"env:BROKER_OK", "env:BROKER_PROJ_OK"})
        return _inject(tmp_path, tmp_path)

    env = asyncio.run(_evaluate(tmp_path, body))
    assert env == {"AGENT_OK": "fake-ok", "AGENT_PROJ_OK": "fake-proj_ok"}
    assert sorted(refs) == ["env:BROKER_OK", "env:BROKER_PROJ_OK"]
    assert providers == []


def test_inject_task_credentials_grants_listed_cloud(
    monkeypatch, cloud_config, policy, tmp_path
):
    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    cloud_config(_CLOUD, {"no": _entry("NO")})
    _, providers = _spy_resolvers(monkeypatch)

    async def body():
        policy({"cloud:aws"})
        return _inject(tmp_path)

    env = asyncio.run(_evaluate(tmp_path, body))
    assert env == {"AWS_SESSION_TOKEN": "fake-cloud"}
    assert providers == ["aws"]


@pytest.mark.parametrize("has_spec_dir", [True, False])
def test_inject_task_credentials_lane_on_without_grant(
    monkeypatch, cloud_config, policy, tmp_path, has_spec_dir
):
    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    cloud_config(_CLOUD, {"ok": _entry("OK")})
    assert _inject(tmp_path if has_spec_dir else None) == {}


_OK = {"AGENT_OK": "fake-ok"}


@pytest.mark.parametrize(
    ("grants", "expected"),
    [
        (({"env:BROKER_OK"}, None), [_OK, {}]),
        ((None, {"env:BROKER_OK"}), [{}, _OK]),
        (
            (
                {"env:BROKER_OK", "env:BROKER_NO"},
                {"env:BROKER_OK", "env:BROKER_PROJ_OK"},
            ),
            [_OK, _OK],
        ),
    ],
    ids=["first-granted", "second-granted", "narrowed"],
)
def test_inject_task_credentials_needs_own_grant(
    monkeypatch, cloud_config, policy, tmp_path, grants, expected
):
    """Overlapping evaluations of one spec: own grant, narrowed by the others."""
    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    cloud_config(
        {}, {"ok": _entry("OK"), "no": _entry("NO"), "proj_ok": _entry("PROJ_OK")}
    )

    async def scenario():
        release = asyncio.Event()
        envs: list[dict] = [{}, {}]

        async def evaluation(index: int, ready: asyncio.Event):
            async def body():
                policy(grants[index])
                ready.set()
                await release.wait()
                envs[index] = _inject(tmp_path)
                return True

            return await _evaluate(tmp_path, body)

        tasks = []
        for index in (0, 1):
            ready = asyncio.Event()
            tasks.append(asyncio.create_task(evaluation(index, ready)))
            await asyncio.wait_for(ready.wait(), 10)
        outside = _inject(tmp_path)
        release.set()
        await asyncio.gather(*tasks)
        return envs, outside

    envs, outside = asyncio.run(scenario())
    assert outside == {}
    assert envs == expected


def test_inject_task_credentials_grant_ends_with_evaluation(
    monkeypatch, cloud_config, policy, tmp_path
):
    """A task created inside the evaluation copied its context; it keeps nothing."""
    from tools.runners.sandbox_credentials import _allowed_refs

    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    cloud_config({}, {"ok": _entry("OK")})

    async def scenario():
        second_running, release_second = asyncio.Event(), asyncio.Event()
        release_child = asyncio.Event()
        child: list[asyncio.Task] = []

        async def late():
            await release_child.wait()
            return _inject(tmp_path)

        async def second_body():
            policy(None)
            second_running.set()
            await release_second.wait()
            return True

        async def first_body():
            policy({"env:BROKER_OK"})
            child.append(asyncio.create_task(late()))
            second = asyncio.create_task(_evaluate(tmp_path, second_body))
            await asyncio.wait_for(second_running.wait(), 10)
            child.append(second)
            return True

        await _evaluate(tmp_path, first_body)
        # the shared entry is still there, so it is not why the child gets nothing
        assert "env:BROKER_OK" in _allowed_refs(tmp_path)
        release_child.set()
        env = await child[0]
        release_second.set()
        await child[1]
        return env

    assert asyncio.run(scenario()) == {}


def test_inject_task_credentials_empty_grant(cloud_config, policy, tmp_path):
    cloud_config(_CLOUD, {"ok": _entry("OK")})
    policy(set())
    assert _inject(tmp_path) == {}


def test_inject_task_credentials_gate_error_injects_nothing(
    monkeypatch, cloud_config, policy, tmp_path
):
    from tfactory_secrets.broker import inject_task_credentials
    from tools.runners import sandbox_credentials

    def broken(_spec_dir):
        raise RuntimeError("policy unreadable")

    cloud_config(_CLOUD, {"ok": _entry("OK")})
    refs, providers = _spy_resolvers(monkeypatch)
    monkeypatch.setattr(sandbox_credentials, "agent_allowed_refs", broken)
    env = {"A": "1"}
    assert inject_task_credentials(env, spec_dir=tmp_path) == {"A": "1"}
    assert refs == [] and providers == []


def test_apply_to_env_merges(monkeypatch, cloud_config, tmp_path):
    from tfactory_secrets.broker import CredentialBroker

    monkeypatch.setenv("TK", "v")
    cloud_config({"aws": {"ref": "env:TK", "as": "AWS_SESSION_TOKEN"}})
    with CredentialBroker(spec_dir=tmp_path, egress_allowed=True) as b:
        b.resolve_cloud("aws")
        env = {"EXISTING": "1"}
        b.apply_to_env(env)
        assert env["EXISTING"] == "1" and env["AWS_SESSION_TOKEN"] == "v"

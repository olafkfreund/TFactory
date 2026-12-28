"""``extraEnv`` reaches the portal pod and the regression CronJob (#1936)."""

from __future__ import annotations

import subprocess

import pytest
import yaml

_BASE = [
    "postgres.externalSecretName=test-pg",
    "regressionSchedule.enabled=true",
    "regressionSchedule.projects[0]=demo",
    "workspaces.enabled=true",
]

_VALUES = """
extraEnv:
  - name: S3_ENDPOINT
    value: http://minio:9000
  - name: S3_SECRET_KEY
    valueFrom:
      secretKeyRef:
        name: store
        key: secret-key
"""


def _template(chart_dir, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["helm", "template", "test-release", str(chart_dir), *args]
    for kv in _BASE:
        cmd += ["--set", kv]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _envs(rendered: str) -> dict[str, list[dict]]:
    out = {}
    for doc in yaml.safe_load_all(rendered):
        if doc and doc["kind"] == "Deployment":
            out["portal"] = doc["spec"]["template"]["spec"]["containers"][0]["env"]
        elif doc and doc["kind"] == "CronJob":
            pod = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
            out["cronjob"] = pod["containers"][0]["env"]
    return out


@pytest.mark.helm
def test_extra_env_reaches_portal_and_cronjob(
    helm_available, chart_dir, tmp_path
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(_VALUES)
    res = _template(chart_dir, "-f", str(values))
    assert res.returncode == 0, res.stderr
    envs = _envs(res.stdout)
    assert set(envs) == {"portal", "cronjob"}
    for entry in yaml.safe_load(_VALUES)["extraEnv"]:
        for workload, env in envs.items():
            assert entry in env, workload


@pytest.mark.helm
def test_empty_extra_env_adds_nothing(helm_available, chart_dir) -> None:
    res = _template(chart_dir, "--set-json", "extraEnv=[]")
    assert res.returncode == 0, res.stderr
    assert res.stdout == _template(chart_dir).stdout


@pytest.mark.helm
def test_extra_env_entry_without_name_is_refused(helm_available, chart_dir) -> None:
    res = _template(chart_dir, "--set", "extraEnv[0].value=x")
    assert res.returncode != 0
    assert "name" in res.stderr

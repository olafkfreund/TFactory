"""The regression CronJob ends a stuck run and sets no unused variable (#1940). Offline `helm template`."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[2] / "charts" / "tfactory"
ON = ("regressionSchedule.enabled=true", "workspaces.enabled=true")
LIMIT = "regressionSchedule.activeDeadlineSeconds"

pytestmark = [
    pytest.mark.helm,
    pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed"),
]


def _template(
    *sets: str, values: Path | None = None
) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", "rel", str(CHART_DIR)]
    if values:
        args += ["-f", str(values)]
    for item in (*ON, *sets):
        args += ["--set", item]
    return subprocess.run(args, capture_output=True, text=True, timeout=60)


def _job(*sets: str) -> dict[str, Any]:
    result = _template(*sets)
    assert result.returncode == 0, result.stderr
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    (cron,) = [d for d in docs if d["kind"] == "CronJob"]
    return cron["spec"]["jobTemplate"]["spec"]


def test_default_limit_ends_a_run_before_the_next_night() -> None:
    assert _job()["activeDeadlineSeconds"] == 23 * 3600


def test_limit_can_be_set() -> None:
    assert _job(f"{LIMIT}=1209600")["activeDeadlineSeconds"] == 1209600


def test_a_large_limit_from_a_values_file_stays_an_integer(tmp_path: Path) -> None:
    # Without `int64` a values-file number this large renders as 1.2096e+06.
    values = tmp_path / "v.yaml"
    values.write_text("regressionSchedule:\n  activeDeadlineSeconds: 1209600\n")
    result = _template(values=values)
    assert "activeDeadlineSeconds: 1209600\n" in result.stdout, result.stderr


def test_null_removes_the_limit() -> None:
    assert "activeDeadlineSeconds" not in _job(f"{LIMIT}=null")


@pytest.mark.parametrize("value", ["0", "12h"])
def test_a_useless_limit_fails_the_render(value: str) -> None:
    assert _template(f"{LIMIT}={value}").returncode != 0


def test_no_unused_workspaces_pvc_variable() -> None:
    pod = _job("rbac.jobSandbox.enabled=true")["template"]["spec"]
    names = [e["name"] for e in pod["containers"][0]["env"]]
    assert "TFACTORY_WORKSPACES_PVC" not in names
    assert "TFACTORY_NIX_RUNNER_IMAGE" in names

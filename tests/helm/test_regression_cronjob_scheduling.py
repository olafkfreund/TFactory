"""The regression CronJob can attach the workspaces volume (#1932). Offline `helm template`."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[2] / "charts" / "tfactory"
ON = ("regressionSchedule.enabled=true", "workspaces.enabled=true")
TOLERATIONS = [{"key": "dedicated", "operator": "Exists", "effect": "NoSchedule"}]
# The chart's own affinity, which the CronJob must not copy.
AFFINITY = {"nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": []}}

pytestmark = [
    pytest.mark.helm,
    pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed"),
]


def _template(*sets: str) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", "rel", str(CHART_DIR)]
    for item in (*ON, *sets):
        args += ["--set", item]
    args += ["--set-json", f"tolerations={json.dumps(TOLERATIONS)}"]
    args += ["--set-json", f"affinity={json.dumps(AFFINITY)}"]
    return subprocess.run(args, capture_output=True, text=True, timeout=60)


def _pods(*sets: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (the server Deployment spec, the CronJob pod spec)."""
    result = _template(*sets)
    assert result.returncode == 0, result.stderr
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    (server,) = [d for d in docs if d["kind"] == "Deployment"]
    (cron,) = [d for d in docs if d["kind"] == "CronJob"]
    return (
        server["spec"],
        cron["spec"]["jobTemplate"]["spec"]["template"]["spec"],
    )


@pytest.mark.parametrize("sets", [(), ("workspaces.accessMode=null",)])
def test_read_write_once_runs_on_the_portal_node(sets: tuple[str, ...]) -> None:
    server, cron = _pods(*sets)
    assert list(cron["affinity"]) == ["podAffinity"]
    (term,) = cron["affinity"]["podAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert term["topologyKey"] == "kubernetes.io/hostname"
    # This release's server pod only, not another release's in the namespace.
    wanted = term["labelSelector"]["matchLabels"]
    assert wanted == {
        **server["selector"]["matchLabels"],
        "app.kubernetes.io/component": "server",
    }
    assert wanted.items() <= server["template"]["metadata"]["labels"].items()
    pod = server["template"]["spec"]
    assert cron["tolerations"] == pod["tolerations"] == TOLERATIONS


def test_read_write_many_is_not_tied_to_the_portal_node() -> None:
    _, cron = _pods("workspaces.accessMode=ReadWriteMany")
    assert "affinity" not in cron
    assert cron["tolerations"] == TOLERATIONS


def test_read_write_once_pod_is_refused() -> None:
    result = _template("workspaces.accessMode=ReadWriteOncePod")
    assert result.returncode != 0
    assert "ReadWriteOncePod" in result.stderr

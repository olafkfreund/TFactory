"""The app data directory can be kept on a volume (#1915). Offline `helm template`."""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[2] / "charts" / "tfactory"

pytestmark = [
    pytest.mark.helm,
    pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed"),
]


def _template(*sets: str) -> subprocess.CompletedProcess[str]:
    args = ["helm", "template", "rel", str(CHART_DIR)]
    for item in sets:
        args += ["--set", item]
    return subprocess.run(args, capture_output=True, text=True, timeout=60)


def _render(*sets: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Return (the server's data volume, the PVCs, the pod securityContext)."""
    result = _template(*sets)
    assert result.returncode == 0, result.stderr
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    (server,) = [d for d in docs if d["kind"] == "Deployment"]
    volumes = server["spec"]["template"]["spec"]["volumes"]
    (data,) = [v for v in volumes if v["name"] == "tfactory-data"]
    claims = [d for d in docs if d["kind"] == "PersistentVolumeClaim"]
    return data, claims, server["spec"]["template"]["spec"]["securityContext"]


@pytest.mark.parametrize("sets", [(), ("persistence=null",)])
def test_default_is_still_an_empty_dir(sets: tuple[str, ...]) -> None:
    data, claims, security = _render(*sets)
    assert data == {"name": "tfactory-data", "emptyDir": {}}
    assert claims == []
    assert "fsGroupChangePolicy" not in security


def test_enabled_mounts_a_claim_the_chart_creates() -> None:
    data, (claim,), security = _render(
        "persistence.data.enabled=true", "persistence.data.storageClass=fast"
    )
    assert data["persistentVolumeClaim"]["claimName"] == claim["metadata"]["name"]
    assert claim["metadata"]["name"].endswith("-data")
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert claim["spec"]["resources"]["requests"]["storage"] == "10Gi"
    assert claim["spec"]["storageClassName"] == "fast"
    # Always (the default) would widen saved 0600 files on every mount.
    assert security["fsGroupChangePolicy"] == "OnRootMismatch"
    assert security["fsGroup"] == 65532


def test_a_change_policy_you_set_is_kept() -> None:
    _, _, security = _render(
        "persistence.data.enabled=true",
        "podSecurityContext.fsGroupChangePolicy=Always",
    )
    assert security["fsGroupChangePolicy"] == "Always"


def test_rmux_pins_one_pod_so_read_write_once_renders() -> None:
    data, (claim,), _ = _render(
        "persistence.data.enabled=true", "rmux.enabled=true", "replicaCount=2"
    )
    assert data["persistentVolumeClaim"]["claimName"] == claim["metadata"]["name"]


def test_existing_claim_is_used_and_none_is_created() -> None:
    data, claims, _ = _render(
        "persistence.data.enabled=true", "persistence.data.existingClaim=mine"
    )
    assert data["persistentVolumeClaim"] == {"claimName": "mine"}
    assert claims == []


def test_existing_claim_is_held_to_the_same_replica_rule() -> None:
    sets = ("persistence.data.enabled=true", "persistence.data.existingClaim=mine")
    result = _template(*sets, "replicaCount=2")
    assert result.returncode != 0
    assert "ReadWriteMany" in result.stderr
    _render(*sets, "replicaCount=2", "persistence.data.accessMode=ReadWriteMany")


def test_readme_does_not_upgrade_in_the_same_block_as_the_copy_out() -> None:
    """A pasted block runs on after a failed command; the upgrade must not."""
    readme = (CHART_DIR / "README.md").read_text()
    blocks = re.findall(r"^```bash\n(.*?)^```", readme, re.M | re.S)
    (copy_out,) = [block for block in blocks if "> tfactory-data.tar" in block]
    assert "helm upgrade" not in copy_out


@pytest.mark.skipif(shutil.which("busybox") is None, reason="busybox not installed")
def test_readme_copy_commands_keep_dotfiles_and_modes(tmp_path: Path) -> None:
    """Run the README's copy-out and copy-in with busybox, as the image has it."""
    readme = (CHART_DIR / "README.md").read_text()
    out, back = re.findall(r"^ *kubectl exec .*?-- sh -c '([^']+)'", readme, re.M)
    bin_dir, src, dst = tmp_path / "bin", tmp_path / "src", tmp_path / "dst"
    for folder in (bin_dir, src / ".d", dst):
        folder.mkdir(parents=True)
    for applet in ("sh", "find", "tar"):
        (bin_dir / applet).symlink_to(Path(str(shutil.which("busybox"))).resolve())
    modes = {".jwt_secret": 0o600, ".d/a b": 0o640, "-n": 0o660}
    for name, mode in modes.items():
        (src / name).write_text(name)
        (src / name).chmod(mode)
    (dst / ".jwt_secret").write_text("made by the new pod")

    def run(command: str, data: bytes = b"") -> bytes:
        folder = str(src if command == out else dst)
        command = command.replace("/home/nonroot/.tfactory", folder)
        return subprocess.run(
            [str(bin_dir / "sh"), "-c", command],
            input=data,
            env={"PATH": str(bin_dir)},
            umask=0o077,  # the command itself must not narrow the saved modes
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout

    run(back, run(out))
    for name, mode in modes.items():
        assert (dst / name).read_text() == name
        assert stat.S_IMODE((dst / name).stat().st_mode) == mode, name


@pytest.mark.parametrize(
    "sets",
    [
        ("replicaCount=2",),
        ("autoscaling.enabled=true", "autoscaling.maxReplicas=3"),
        # The Deployment still starts 2 pods, whatever the HPA's ceiling is.
        ("replicaCount=2", "autoscaling.enabled=true", "autoscaling.maxReplicas=1"),
    ],
)
def test_read_write_once_refuses_several_replicas(sets: tuple[str, ...]) -> None:
    result = _template("persistence.data.enabled=true", *sets)
    assert result.returncode != 0
    assert "ReadWriteMany" in result.stderr
    _, (claim,), _ = _render(
        "persistence.data.enabled=true",
        "persistence.data.accessMode=ReadWriteMany",
        "persistence.data.size=25Gi",
        *sets,
    )
    assert claim["spec"]["accessModes"] == ["ReadWriteMany"]
    assert claim["spec"]["resources"]["requests"]["storage"] == "25Gi"
    assert _template(*sets).returncode == 0

"""Four narrow cases of the repository identity check (#1839)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
from agents import source_identity as si
from agents.verify_dispatch import VerifyJobConfig, build_verify_job_manifest
from fastapi import HTTPException

# So ``from server.routes...`` resolves when this file runs alone.
WEB_SERVER_PATH = Path(__file__).parent.parent / "apps" / "web-server"
if str(WEB_SERVER_PATH) not in sys.path:
    sys.path.insert(0, str(WEB_SERVER_PATH))


@pytest.fixture
def spec(tmp_path: Path) -> Path:
    spec = tmp_path / "workspaces" / "demo" / "specs" / "001"
    (spec / "context").mkdir(parents=True)
    return spec


def _write(spec: Path, source: dict) -> None:
    (spec / "context" / "source.json").write_text(json.dumps(source))


@pytest.mark.parametrize(
    ("url", "want"),
    [
        # IPv6: brackets kept, so a port cannot read as part of the address.
        ("ssh://git@[2001:db8::1]:2222/g/p.git", "[2001:db8::1]:2222/g/p"),
        ("ssh://git@[2001:db8::1:2222]/g/p", "[2001:db8::1:2222]/g/p"),
        ("https://[2001:DB8::1]:443/g/p", "[2001:db8::1]/g/p"),
        ("git://[::1]:9418/g/p", "[::1]/g/p"),
        # Transports the check does not know are refused.
        ("ftp://github.com/acme/widgets", None),
        ("ftps://github.com/acme/widgets", None),
        ("rsync://github.com/acme/widgets", None),
        ("foo://github.com/acme/widgets", None),
        ("HTTPS://github.com/acme/widgets", None),
        ("FILE:///srv/repo", None),
        ("://github.com/acme/widgets", None),
        ("ext::sh -c anything", None),
        ("hg::https://github.com/acme/widgets", None),
        ("foo::github.com/acme/widgets", None),
        # No host: git takes one from the path.
        ("https:///srv/repo", None),
        ("ssh:///srv/repo", None),
        ("my_helper::acme/widgets", None),
        ("user@git.example.com::acme/widgets", None),
        # A bracketed host that is not an IPv6 address: git may read a port in it.
        ("[git@git.example.com:2222]:g/p", None),
        ("git@[git.example.com:2222]:g/p", None),
        ("[git@git.example.com]:2222]:g/p", None),
        ("git[@git.example.com:2222]:g/p", None),
        ("[git.example.com]:g/p", None),
        ("git@[fe80::zz]:g/p", None),
        # The same repository as its ssh:// form.
        ("git@[2001:DB8::1]:g/p", "[2001:db8::1]/g/p"),
        ("[::1]:g/p.git", "[::1]/g/p"),
        # Forms that work today and keep working.
        ("https://github.com/Acme/Widgets.git", "github.com/acme/widgets"),
        ("http://git.example.com:8080/g/p", "git.example.com:8080/g/p"),
        ("ssh://git@github.com/acme/widgets.git", "github.com/acme/widgets"),
        ("git+ssh://git@github.com/acme/widgets", "github.com/acme/widgets"),
        ("ssh+git://git@github.com/acme/widgets", "github.com/acme/widgets"),
        ("git://git.example.com/g/p.git", "git.example.com/g/p"),
        ("ssh://git@10.0.0.5:2222/g/p", "10.0.0.5:2222/g/p"),
        ("git@github.com:Acme/Widgets.git", "github.com/acme/widgets"),
        ("git.example.com:g/p", "git.example.com/g/p"),
        ("git@git.example.com:2222]:g/p", "git.example.com/2222]:g/p"),
        ("/srv/repos/[a]:b", "/srv/repos/[a]:b"),
        ("git.example.com:g/a::b", "git.example.com/g/a::b"),
        ("file:///srv/repos/proj", "/srv/repos/proj"),
        ("/srv/repos/a::b", "/srv/repos/a::b"),
    ],
)
def test_origin_forms(url: str, want: str | None) -> None:
    assert si.normalize_remote(url) == want


def _expand(value: str, env: dict[str, str]) -> str:
    """Kubernetes' env value expansion: ``$$`` is ``$``; ``$(NAME)`` of an
    earlier variable is replaced; anything else stays as written."""
    return re.sub(
        r"\$\$|\$\(([^)]*)\)",
        lambda m: "$" if m[0] == "$$" else env.get(m[1], m[0]),
        value,
    )


def test_a_variable_reference_in_a_branch_reaches_the_job_unchanged(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = {"branch": "feat/$(JOB_ID)-$(FACTORY_SERVICE)-$(NOPE)-$$(JOB_ID)-$"}
    _write(spec, source)
    si.record(spec, source)
    cfg = VerifyJobConfig(
        job_id="demo:001-verify",
        image="img",
        spec_subpath="workspaces/demo/specs/001",
        project_subpath="workspaces/demo",
        nix_store_pvc="tfactory-nix-store",
        workspace_uri="s3://bucket/workspace.tar.gz",
        source_identity=si.job_env(spec),
    )
    manifest = build_verify_job_manifest(cfg)

    seen: dict[str, str] = {}
    for item in manifest["spec"]["template"]["spec"]["containers"][0]["env"]:
        if "value" in item:
            seen[item["name"]] = _expand(item["value"], seen)

    assert seen[si.ENV] == cfg.source_identity
    monkeypatch.setenv(si.ENV, seen[si.ENV])
    si.check(spec)
    assert si.load(spec)["branch"] == source["branch"]


@pytest.mark.parametrize(
    "verdicts",
    [None, {"verdicts": [{"verdict": "reject"}]}],
    ids=["no-verdicts", "none-accepted"],
)
def test_merge_reports_identity_mismatch_before_verdicts(
    spec: Path, monkeypatch: pytest.MonkeyPatch, verdicts: dict | None
) -> None:
    from server.routes import tfactory_tasks as routes

    source = {"branch": "feat/a"}
    _write(spec, source)
    si.record(spec, source)
    _write(spec, {"branch": "evil"})
    if verdicts:
        (spec / "findings").mkdir()
        (spec / "findings" / "verdicts.json").write_text(json.dumps(verdicts))
    monkeypatch.setattr(routes, "_find_spec_dir", lambda *a: spec)

    with pytest.raises(HTTPException) as caught:
        routes.merge_accepted_tests("001", routes.MergeRequest())
    assert (caught.value.status_code, caught.value.detail) == (
        409,
        "identity_mismatch: branch",
    )

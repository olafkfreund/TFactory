"""Any image that upgrades packages must be able to re-run that upgrade.

CFactory#440 hit this twice, one level apart:

1. The backend image ran `apt-get upgrade`, but every workflow built it with
   `cache-from`, so the layer was served from cache and never re-ran. The
   upgrade was real; its result was frozen at whatever the distro shipped the
   day the layer was first built. Trivy failed on CVE-2026-14456 (openssl).
2. Fixing that left the FRONTEND image still failing -- it had no upgrade
   layer at all. A guard that only looked at the root Dockerfile could not see
   it.

So the rule is per-build, not per-repo: follow each cached build step to the
Dockerfile it names, and if that Dockerfile upgrades packages, require the
cache-bust arg on both sides. Images with no upgrade layer are out of scope
here (a separate policy question) rather than silently passing as "fine".
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOWS = _ROOT / ".github/workflows"
_STEP = re.compile(r"^(\s*)- (?:name|id|uses):.*$", re.M)
_FILE = re.compile(r"^\s*file:\s*(\S+)\s*$", re.M)
_UPGRADE = re.compile(r"(apt-get|apk)\s+upgrade")
# A Dockerfile COMMENT is not an upgrade layer. `_UPGRADE` used to be searched
# against the raw file, so a comment mentioning `apk upgrade` counted as one --
# and the comment most likely to say those words is the one explaining that an
# image has no apk at all and therefore cannot be refreshed that way. That is
# exactly what happened on TFactory#1223: a base-tag bump whose comment read
# "the fleet's daily `apk upgrade` security refresh cannot reach it" was failed
# by this test for having an unrefreshable upgrade layer it does not have.
#
# Strip comments before searching. Line continuations do not need unfolding: a
# `#` line inside a RUN continuation ends the instruction in Docker anyway.
_COMMENT = re.compile(r"^\s*#.*$", re.M)


def _upgrades(text: str) -> bool:
    """True when the Dockerfile actually RUNS a package upgrade."""
    return bool(_UPGRADE.search(_COMMENT.sub("", text)))


def _cached_builds():
    """Yield (workflow, dockerfile_path, step_body) for cached image builds."""
    for wf in sorted(_WORKFLOWS.glob("*.yml")):
        text = wf.read_text()
        steps = list(_STEP.finditer(text))
        for i, m in enumerate(steps):
            end = steps[i + 1].start() if i + 1 < len(steps) else len(text)
            body = text[m.start() : end]
            fm = _FILE.search(body)
            if not fm or "cache-from" not in body:
                continue
            yield wf.name, _ROOT / fm.group(1), body


def test_every_cached_upgrade_layer_can_be_rebuilt():
    offenders = []
    for wf, dockerfile, body in _cached_builds():
        if not dockerfile.is_file():
            continue
        if not _upgrades(dockerfile.read_text()):
            continue  # no upgrade layer to freeze
        if "SECURITY_REFRESH" not in body:
            offenders.append(
                f"{wf} -> {dockerfile.relative_to(_ROOT)} (build arg missing)"
            )

    assert not offenders, (
        "cached build of an image that upgrades packages, with no cache-bust: "
        f"the upgrade will never re-run: {offenders}"
    )


def test_the_arg_is_consumed_where_it_is_declared():
    """Declared but never referenced busts nothing."""
    inert = []
    for _wf, dockerfile, _body in _cached_builds():
        if not dockerfile.is_file():
            continue
        body = dockerfile.read_text()
        if "ARG SECURITY_REFRESH" in body and "${SECURITY_REFRESH}" not in body:
            inert.append(str(dockerfile.relative_to(_ROOT)))

    assert not inert, f"SECURITY_REFRESH declared but never referenced: {inert}"


def test_the_scan_is_not_vacuous():
    """A checker that inspects nothing looks identical to one that finds nothing."""
    assert list(_cached_builds()), "no cached image builds found at all"


# --- runner images -------------------------------------------------------
# These are built from a MATRIX (`file: docker/...-${{ matrix.runner }}/...`),
# so the workflow-based checks above cannot resolve them to a real path. They
# get a direct file-level check instead, rather than being quietly uncovered.

_RUNNERS = sorted((_ROOT / "docker").glob("*/Dockerfile"))


def test_apt_based_runner_images_upgrade_their_packages():
    """These images shipped no upgrade layer at all, so they carried whatever
    the pinned base tag was built with, indefinitely."""
    missing = []
    for f in _RUNNERS:
        body = f.read_text()
        if "apt-get" not in body:
            continue  # not a Debian/Ubuntu base (e.g. nixos/nix)
        if not _upgrades(body):
            missing.append(f.parent.name)

    assert not missing, f"runner image with no security-upgrade layer: {missing}"


def test_runner_upgrade_layers_can_be_rebuilt():
    """An upgrade layer with no cache-bust runs once and then freezes."""
    frozen = []
    for f in _RUNNERS:
        body = f.read_text()
        if not _upgrades(body):
            continue
        if "ARG SECURITY_REFRESH" not in body or "${SECURITY_REFRESH}" not in body:
            frozen.append(f.parent.name)

    assert not frozen, f"runner upgrade layer with no cache-bust: {frozen}"


def test_a_comment_mentioning_apk_upgrade_is_not_an_upgrade_layer():
    """The comment most likely to say "apk upgrade" is the one explaining that
    an image has no apk and cannot be refreshed that way.

    TFactory#1223 was blocked by exactly that: a base-tag bump whose comment
    read "the fleet's daily `apk upgrade` security refresh cannot reach it" was
    failed for having an unrefreshable upgrade layer it does not have. Searching
    the raw file cannot tell an instruction from a note about one.
    """
    assert not _upgrades(
        "# the daily `apk upgrade` cannot reach this image\nFROM nixos/nix:2.35.2\n"
    )
    assert not _upgrades("#RUN apt-get upgrade -y\nFROM debian\n")
    # ...and a real instruction still counts, including after a comment.
    assert _upgrades("# note about upgrades\nRUN apk upgrade --no-cache\n")
    assert _upgrades("RUN apt-get update && apt-get upgrade -y\n")


# --- application image (Factory#3880) ------------------------------------
# Release builds must not pull from Chainguard. Wolfi packages are installed
# in docker/base.Dockerfile; the root Dockerfile starts from the GHCR base.
_PACKAGE_INDEX = re.compile(
    r"\bapk\s+(?:add|upgrade|del)\b|^\s*FROM\s+(?:--\S+\s+)*cgr\.dev/",
    re.M | re.I,
)


def _instructions(dockerfile: str) -> str:
    """The Dockerfile without comment lines, continuations joined."""
    lines = [ln for ln in dockerfile.splitlines() if not ln.lstrip().startswith("#")]
    return re.sub(r"\\[ \t]*\n", " ", "\n".join(lines))


def test_the_application_dockerfile_does_not_touch_the_package_index():
    # Not vacuous: the pattern matches each form, and the scan read a real file.
    for bad in (
        "RUN apk add --no-cache curl\n",
        "RUN apk \\\n    # why\n    add curl\n",
        "RUN apk upgrade\n",
        "RUN apk del pip\n",
        "FROM cgr.dev/chainguard/python:latest-dev AS runtime\n",
        "FROM --platform=$BUILDPLATFORM cgr.dev/chainguard/python AS runtime\n",
    ):
        assert _PACKAGE_INDEX.search(_instructions(bad)), bad
    assert not _PACKAGE_INDEX.search(_instructions("# RUN apk add curl\n"))
    text = _instructions((_ROOT / "Dockerfile").read_text())
    assert re.search(r"^FROM \S+ AS runtime$", text, re.M)

    hits = [m.group(0).strip() for m in _PACKAGE_INDEX.finditer(text)]
    assert not hits, (
        f"root Dockerfile touches the Chainguard package index: {hits}. "
        "Install packages in docker/base.Dockerfile (Factory#3880)."
    )


def test_the_application_installs_the_wheel_the_base_builds() -> None:
    # real_ladybug has no cp315 wheel: the base builds it, the application
    # must take it from there and never compile it (Factory#4000).
    base = _instructions((_ROOT / "docker/base.Dockerfile").read_text())
    assert re.search(r"^COPY --from=ladybug-wheel /wheels /opt/wheels$", base, re.M)
    # The compiled source archive is pinned by hash.
    assert "--require-hashes" in base
    assert re.search(r"real_ladybug==[\d.]+ --hash=sha256:[0-9a-f]{64}\b", base)
    app = _instructions((_ROOT / "Dockerfile").read_text())
    install = [ln for ln in app.splitlines() if "pip install" in ln]
    assert len(install) == 1, install
    steps = [
        " ".join(step.partition("pip install ")[2].split())
        for step in install[0].split("&&")
    ]
    # Everything else from the lock, by hash and ready-made (Factory#4091).
    lock = "/home/projects/MagesticAI/requirements.lock"
    assert [steps[0], steps[2]] == [
        f"--no-cache-dir --only-binary=:all: --require-hashes -r {lock}",
        "--no-cache-dir --no-index --no-deps --find-links /opt/wheels -r /tmp/ladybug.txt",
    ]


def test_base_bumps_merge_themselves_only_while_the_required_job_builds_them() -> None:
    # Dependabot bumps of docker/base.Dockerfile merge without a person
    # (Factory#4000). That is safe only while a required job builds the
    # base and the application on it.
    automerge = (_WORKFLOWS / "dependabot-digest-automerge.yml").read_text()
    patterns = re.findall(r"grep -qvE '([^']+)'", automerge)
    assert len(patterns) == 1, patterns
    only_dockerfiles = re.compile(patterns[0])
    assert only_dockerfiles.search("Dockerfile")
    assert only_dockerfiles.search("docker/base.Dockerfile")
    assert not only_dockerfiles.search("apps/backend/x.py")
    # Only the base is built by the required job; other *.Dockerfile wait for a person.
    assert not only_dockerfiles.search("docker/runners/python.Dockerfile")
    assert not only_dockerfiles.search("docker/runners/base.Dockerfile")

    ci = (_WORKFLOWS / "ci.yml").read_text()
    job = ci[ci.index("\n  docker-acceptance:\n") + 1 :]
    following = re.search(r"^  [A-Za-z0-9_-]+:\s*$", job[1:], re.M)
    job = job[: following.start() + 1] if following else job
    assert "name: docker (P0 acceptance)" in job  # the required check's name
    # A skipped or forgiven job also satisfies a required check.
    header = yaml.safe_load(ci)["jobs"]["docker-acceptance"]
    assert not {"if", "needs", "continue-on-error"} & header.keys()
    assert "fetch-depth: 2" in job
    # The whole step is pinned: a dropped build or import, an `|| true`, an
    # early exit, an `if:` or a `continue-on-error` must each fail this test.
    start = job.index("- name: Base change, build the base and the application on it")
    step = job[start : job.index("\n      - ", start)]
    lines = [
        line.strip()
        for line in step.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert (
        lines
        == r"""
- name: Base change, build the base and the application on it
run: |
set -euo pipefail
if [ "$GITHUB_EVENT_NAME" != pull_request ] || git diff --quiet HEAD^1 HEAD -- docker/base.Dockerfile; then
echo 'docker/base.Dockerfile is not changed by a pull request: nothing to build'
exit 0
fi
df -h
docker buildx build --builder default -f docker/base.Dockerfile --target runtime -t tfactory-base:pr .
work="$(mktemp -d)"
git archive HEAD | tar -x -C "$work"
sed -i -E 's|^FROM ghcr\.io/olafkfreund/tfactory-base:[^ ]+ AS runtime$|FROM tfactory-base:pr AS runtime|' "$work/Dockerfile"
grep -qx 'FROM tfactory-base:pr AS runtime' "$work/Dockerfile"
docker buildx build --builder default -t tfactory:base-pr "$work"
docker run --rm tfactory:base-pr /home/projects/MagesticAI/.venv/bin/python \
-c 'import sys, real_ladybug; print("application on the changed base:", sys.version, real_ladybug.__version__)'
""".strip().splitlines()
    )

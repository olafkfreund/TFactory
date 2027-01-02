"""Live dispatch of the RFC-0013 DRY-RUN deploy lane (#597).

The deploy executor (``tools/runners/deploy_runner``) and the gate
(``agents/deploy_policy`` → ``triager._deploy_gate_annotation``) both shipped
under RFC-0013, but nothing in the live verify pipeline ever produced the proof
the gate reads — so the gate could only ever block a high-risk change for lack of
a proof. This module is the missing dispatch: when a spec's contract marks the
change **high-risk** or **production**, it runs the DRY-RUN deploy lane and
persists ``findings/deploy_verification.json`` so the triager's deploy-gate reads
a *real* proof (and a passing dry-run can clear the hold).

DRY-RUN only: ``deploy_runner.assert_dry_run`` guards every step, so no real
apply can run (RFC-0006 VAL-4 is never produced here). Best-effort: any failure
degrades to a record without a proof and never breaks the verify pipeline.
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from agents.committed_env import is_committed, verified_checkout
from tools.runners.deploy_runner import KUSTOMIZATIONS, StepResult
from tools.runners.lane_dispatch import dispatch_deploy_lane

_log = logging.getLogger(__name__)

# File names / suffixes the deploy lane keys on — mirrors deploy_runner's
# _TERRAFORM_GLOBS / _HELM_GLOBS / _K8S_GLOBS so ``_matches`` detects the lane.
_CHART_NAMES = ("Chart.yaml", "values.yaml")  # what the helm step keys on
_IAC_NAMES = (*_CHART_NAMES, *KUSTOMIZATIONS)
_CHART_FOLDERS = ("templates", "crds", "charts", "ci")


def _persist_deploy_verification(
    spec_dir: Path, verification: dict[str, object]
) -> None:
    """Write the gate-normalized VAL block to ``findings/deploy_verification.json``
    — the exact artifact the triager's deploy-gate reads. Mirrors the persistence
    ``lane_dispatch.dispatch_deploy_lane`` does for the local path, so the Nix
    path produces the same proof file. Best-effort: a write error is swallowed
    (deploy gating must never break the verify pipeline)."""
    import json  # noqa: PLC0415 - lazy

    try:
        findings = spec_dir / "findings"
        findings.mkdir(parents=True, exist_ok=True)
        (findings / "deploy_verification.json").write_text(
            json.dumps(verification, indent=2)
        )
    except OSError as exc:
        # Deliberately non-fatal (see module docstring): a missing proof file
        # just means the deploy gate falls back to "no proof" and holds the
        # change, rather than the verify pipeline crashing. Still log it,
        # since an unexplained gate hold is otherwise hard to debug.
        _log.warning("deploy_verification.json write failed for %s: %s", spec_dir, exc)


def _is_chart_file(path: Path, charts: set[Path]) -> bool:
    """Whether ``path`` is input of a Helm chart and not a manifest."""
    for chart in charts.intersection(path.parents):
        inside = path.relative_to(chart).parts
        if len(inside) == 1:
            if path.name.startswith("values"):
                return True
        elif inside[0] in _CHART_FOLDERS:
            return True
    return False


def _read_kustomization(project_dir: Path, path: Path) -> dict[str, object]:
    """The kustomization, or nothing when it cannot be read: the build reports that."""
    source = (project_dir / path).resolve()
    if not source.is_relative_to(project_dir.resolve()):
        return {}
    try:
        doc = yaml.safe_load(source.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - PyYAML raises KeyError and others on a bad tag
        return {}
    return doc if isinstance(doc, dict) else {}


def _folder_named(project_dir: Path, folder: Path, entry: str) -> Path | None:
    """The folder of the checkout that ``entry`` leads to, links followed."""
    root = project_dir.resolve()
    try:
        target = (root / os.path.normpath(folder / entry)).resolve()
    except (ValueError, OSError, RuntimeError):  # a NUL in the name, a link loop
        return None
    return target.relative_to(root) if target.is_relative_to(root) else None


def _kustomizations_to_build(project_dir: Path, paths: list[Path]) -> set[Path]:
    """The kustomizations that the build of no other one covers."""
    docs = {path: _read_kustomization(project_dir, path) for path in paths}
    components = {p for p, doc in docs.items() if doc.get("kind") == "Component"}
    uses: dict[Path, set[Path]] = {path.parent: set() for path in paths}
    for path, doc in docs.items():
        for field in ("resources", "bases", "components"):
            entries = doc.get(field)
            for entry in entries if isinstance(entries, list) else []:
                if isinstance(entry, str):
                    folder = _folder_named(project_dir, path.parent, entry)
                    if folder in uses:
                        uses[path.parent].add(folder)

    # Start from what is built for sure: neither used by another one nor a component.
    # A cycle that nothing else uses is never reached, so its build reports it.
    used = set().union(*uses.values())
    todo = [p.parent for p in paths if p.parent not in used and p not in components]
    covered: set[Path] = set()
    while todo:
        new = uses[todo.pop()] - covered
        covered |= new
        todo.extend(new)
    return {p for p in paths if p.parent not in covered and p not in components}


def _only_inputs(project_dir: Path, files: list[Path]) -> list[Path]:
    """Leave out chart files and what the build of a kustomization covers (#2015)."""
    charts = {f.parent for f in files if f.name == "Chart.yaml"}
    files = [
        f
        for f in files
        if f.name in _CHART_NAMES or not _is_yaml(f) or not _is_chart_file(f, charts)
    ]
    kustomizations = [f for f in files if f.name in KUSTOMIZATIONS]
    build = _kustomizations_to_build(project_dir, kustomizations)
    folders = {f.parent for f in kustomizations}
    return [
        f
        for f in files
        if f in build
        or f.name in _CHART_NAMES
        or not (_is_yaml(f) and folders.intersection(f.parents))
    ]


def _is_yaml(path: Path) -> bool:
    return path.suffix in (".yaml", ".yml") or path.name in KUSTOMIZATIONS


def _discover_deploy_files(project_dir: Path) -> list[str]:
    """Repo-relative paths of the IaC files the deploy lane keys on.

    ``deploy_runner.plan_deploy_steps`` detects from them which step families apply.
    The kubectl steps check exactly the manifests and kustomizations in this list.
    """
    files: list[Path] = []
    for path in project_dir.rglob("*"):
        if not path.is_file():
            continue
        name = path.name
        is_iac = (
            path.suffix == ".tf"
            or name in _IAC_NAMES
            or name.endswith(".tf.json")
            or name.endswith(".k8s.yaml")
            or ("k8s" in path.parts and path.suffix in (".yaml", ".yml"))
        )
        if is_iac:
            files.append(path.relative_to(project_dir))
    return [str(path) for path in _only_inputs(project_dir, files)]


def _project_run_fn(project_dir: Path) -> Callable[[tuple[str, ...]], StepResult]:
    """A step runner that shells out **in the project dir**.

    Mirrors ``deploy_runner._default_run_fn`` but sets ``cwd`` so terraform/helm/
    kubectl operate on the built code (they read the working directory).
    """

    def run(argv: tuple[str, ...]) -> StepResult:
        if "-k" in argv:  # the build reads files that the checkout names
            return StepResult(
                name=argv[0],
                level="VAL-2",
                status="not_run",
                reason="the build of a Kustomize folder needs the isolated runner",
            )
        proc = subprocess.run(  # noqa: S603 - argv from fixed deploy descriptors
            list(argv),
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
            cwd=str(project_dir),
        )
        status = "passed" if proc.returncode == 0 else "failed"
        return StepResult(
            name=argv[0],
            level="VAL-0",
            status=status,
            returncode=proc.returncode,
            output=(proc.stdout or "") + (proc.stderr or ""),
            reason=None if status == "passed" else f"exit {proc.returncode}",
        )

    return run


def _not_on_the_host(argv: tuple[str, ...]) -> StepResult:
    return StepResult(
        name=argv[0],
        level="VAL-0",
        status="not_run",
        reason="no Nix job ran it, and the host is not used for an app that is "
        "tested with its own flake.nix",
    )


def maybe_run_deploy_lane(
    spec_dir: Path,
    project_dir: Path,
    *,
    run_fn: Callable[[tuple[str, ...]], StepResult] | None = None,
    tool_available: Callable[[str], bool] | None = None,
) -> dict[str, object] | None:
    """Dispatch the DRY-RUN deploy lane iff the contract requires it (#597).

    Reads the spec's task contract; when its ``deployment`` block marks the change
    high-risk or production, runs the dry-run deploy lane against the built code
    and persists ``findings/deploy_verification.json`` (the proof the triager's
    deploy-gate reads).

    Returns the gate-normalized verification block, or ``None`` when the lane is
    not required or on any error (best-effort — never raises into the pipeline).

    ``run_fn`` / ``tool_available`` are injectable for tests; live runs default to
    a cwd-scoped subprocess runner and ``shutil.which`` tool detection (a tool
    absent from the runner is an honest ``not_run``, never a silent pass).
    """
    try:
        from agents.deploy_policy import (  # noqa: PLC0415 - lazy, avoids import cycle
            deploy_requirement_from_contract,
            deployment_block_from_contract,
            record_no_deploy_result,
            reset_deploy_verification,
        )
        from agents.task_contract import read_task_contract  # noqa: PLC0415 - lazy

        reset_deploy_verification(Path(spec_dir))
        contract = read_task_contract(Path(spec_dir))
        requirement = deploy_requirement_from_contract(contract)
        if not requirement.required:
            return None

        block = deployment_block_from_contract(contract) or {}
        raw_scans = block.get("required_scans")
        required_scans = (
            [str(s) for s in raw_scans]
            if isinstance(raw_scans, (list, tuple))
            else None
        )

        with verified_checkout(spec_dir, project_dir) as folder:
            checkout = Path(folder)
            files = _discover_deploy_files(checkout)

            # Prefer the per-task Nix-Job substrate: the live verify pod ships no
            # deploy toolchain, so only the Nix path can produce a *real* proof there
            # (#597). Tests inject ``run_fn`` to drive the deterministic local path;
            # live runs (run_fn is None) try the Nix Job first and fall back to the
            # local runner when the sandbox isn't configured (dev/CI).
            if run_fn is None:
                from agents import nix_env  # noqa: PLC0415 - lazy

                nix_result = nix_env.run_deploy_lane_via_nix(
                    checkout,
                    files=files,
                    required_scans=required_scans,
                    target_level=requirement.target_level,
                    sandbox=nix_env.lane_runner(Path(spec_dir)),
                )
                if nix_result is not None:
                    verification: dict[str, object] = nix_result.verification
                    _persist_deploy_verification(Path(spec_dir), verification)
                    return verification
                if is_committed(Path(spec_dir)):
                    run_fn, tool_available = _not_on_the_host, lambda _tool: True

            result = dispatch_deploy_lane(
                files=files,
                required_scans=required_scans,
                target_level=requirement.target_level,
                spec_dir=Path(spec_dir),
                run_fn=run_fn or _project_run_fn(checkout),
                tool_available=tool_available,
            )
            if result.deploy_result is None:
                return None
            verification = result.deploy_result.verification
            return verification
    except Exception as exc:  # noqa: BLE001 - deploy gating must never break the verify pipeline
        _log.warning("deploy lane failed for %s", spec_dir, exc_info=True)
        # Only the kind: the message can hold a command line.
        record_no_deploy_result(
            Path(spec_dir), f"the deploy lane failed ({type(exc).__name__})"
        )
        return None

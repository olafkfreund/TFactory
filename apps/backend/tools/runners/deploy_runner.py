"""RFC-0013 deploy lane — DRY-RUN deploy verification (#446).

A "deploy" lane proves that a change *would* ship: it runs the pipeline/manifest
through **dry-run only** tooling and the IaC/container scanners, then maps the
outcome onto an honest RFC-0006 VAL block via the vendored never-overclaim gate.
It NEVER applies anything to a real environment — a production apply (VAL-4) is
held behind the RFC-0013 ``human-approval`` system gate and is never run by the
fleet.

What it runs (only the steps whose files are present in the change):

  - terraform : ``tofu init``/``validate`` (VAL-0) + ``tofu plan`` (VAL-2, no apply)
                via OpenTofu (free/hermetic; unfree ``terraform`` won't nix-eval)
  - helm/k8s  : ``helm template | kubeconform`` and ``kubectl create --dry-run=server``
  - scans     : ``tfsec`` / ``trivy config`` (IaC), reusing the cloud-prowler image
                for container/cloud posture (descriptors in :data:`SCAN_DESCRIPTORS`).

Design: **pure command assembly + an injectable runner**. :func:`run_deploy_lane`
takes a ``run_fn(argv) -> StepResult`` so it is fully unit-testable without any of
the real tools installed and without ever touching a cloud. The honest mapping
to a VAL block lives in :func:`build_deploy_verification` (gate-normalized), and
the production guard lives in :func:`assert_dry_run` — assembling a
``production-apply`` step is a hard error.

This module is dependency-free (stdlib only) so it vendors cleanly and unit-tests
run without Docker.
"""

from __future__ import annotations

import fnmatch
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath

from agents.verification_gate import normalize_verification

__all__ = [
    "SCAN_DESCRIPTORS",
    "DeployLaneResult",
    "DeployStep",
    "ProductionApplyError",
    "StepResult",
    "assert_dry_run",
    "build_deploy_verification",
    "plan_deploy_steps",
    "run_deploy_lane",
]


# --------------------------------------------------------------------------- #
# Production guard — assembling a real apply is a hard error.
# --------------------------------------------------------------------------- #

# Tokens that turn a dry-run command into a real, effectful apply. If any appears
# in an assembled step the lane refuses to run (RFC-0013: prod is never autonomous).
_EFFECTFUL_TOKENS: frozenset[str] = frozenset(
    {
        "apply",  # terraform apply / kubectl apply (without a dry-run flag)
        "destroy",  # terraform destroy
        "install",  # helm install
        "upgrade",  # helm upgrade
        "sync",  # argocd app sync
        "rollout",  # kubectl rollout (restart/undo)
        # Factory#569: the k8s rung now runs `kubectl create --dry-run=server`,
        # so `create` MUST be effectful here — otherwise a bare `kubectl create`
        # (no dry-run flag) would sail through the guard and really write. The
        # sibling mutating verbs were always missing; they are added in the same
        # pass because every one of them routes through this one check.
        "create",  # kubectl create
        "delete",  # kubectl delete
        "replace",  # kubectl replace
        "patch",  # kubectl patch
    }
)
# Flags that make an otherwise-effectful verb safe. A dry-run indicator is a
# FLAG, and it is matched EXACTLY. Two holes were closed here (TFactory#953
# review) once `create` became effectful above and this guard became the only
# thing standing between a generated descriptor and a real write:
#
#   * `plan`/`template`/`validate` used to live in this set. They are bare
#     SUBCOMMANDS, not flags, so ANY token equal to one of them satisfied the
#     check -- `kubectl create -f plan` (a file named `plan`, entirely plausible
#     in a planning pipeline) was accepted and would really write. They were also
#     DEAD: every step that carries them (`tofu plan`, `helm template`,
#     `tofu validate`) contains no effectful token, so they never rescued a
#     command that would otherwise be rejected. Deleting them closes the bypass
#     and loses nothing -- test_assert_dry_run_allows_the_real_lane_spellings
#     pins every argv the lane actually assembles.
#   * The old `t.startswith("--dry-run")` fallback accepted `--dry-run=none`,
#     which is kubectl's "actually do it" value, and `--dry-run=false`. Exact
#     matching is the point.
#
# Fails CLOSED: an unlisted spelling (e.g. kubectl's deprecated `--dry-run=true`)
# raises rather than being waved through. No assembled step uses one.
_DRY_RUN_FLAGS: frozenset[str] = frozenset(
    {
        "--dry-run",
        "--dry-run=server",
        "--dry-run=client",
    }
)


class ProductionApplyError(RuntimeError):
    """Raised when a step would apply to a real environment — never allowed."""


def assert_dry_run(argv: Iterable[str]) -> None:
    """Refuse any argv that would effectfully apply (RFC-0013 prod guard).

    A command is allowed only when it carries no effectful verb, OR when a
    dry-run FLAG is also present (so ``kubectl create --dry-run=server`` passes,
    while ``terraform apply`` / ``helm upgrade`` / a bare ``kubectl create`` are
    rejected). ``terraform plan`` and ``helm template`` pass on the first arm --
    they carry no effectful verb at all, which is why the dry-run set holds only
    flags. Defence-in-depth: every step is checked before it is run.
    """
    tokens = list(argv)
    token_set = set(tokens)
    has_dry_flag = bool(token_set & _DRY_RUN_FLAGS)
    if has_dry_flag:
        return
    effectful = token_set & _EFFECTFUL_TOKENS
    if effectful:
        raise ProductionApplyError(
            f"refusing to run an effectful deploy step {sorted(effectful)} without a "
            f"dry-run flag — production deploys are never autonomous (RFC-0013): "
            f"{' '.join(tokens)}"
        )


# --------------------------------------------------------------------------- #
# Step + scan descriptors.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DeployStep:
    """One dry-run/scan command the deploy lane would run."""

    name: str  # stable id, e.g. "terraform-plan", "tfsec"
    level: str  # the RFC-0006 VAL level this step proves (VAL-0 / VAL-2)
    argv: tuple[str, ...]  # the command (dry-run only — checked by assert_dry_run)
    tool: str  # the binary the step needs on PATH, e.g. "terraform"
    kind: str  # "dry-run" | "scan"
    optional: bool = False  # scans don't fail the lane if the tool is absent


@dataclass(frozen=True)
class StepResult:
    """Outcome of running one :class:`DeployStep`."""

    name: str
    level: str
    status: str  # "passed" | "failed" | "not_run"
    returncode: int | None = None
    reason: str | None = None
    output: str = ""


@dataclass
class DeployLaneResult:
    """What the deploy lane hands back to the executor / merge policy."""

    steps: list[StepResult] = field(default_factory=list)
    verification: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """True when no executed step failed (a tool-absent skip is not a failure)."""
        return not any(s.status == "failed" for s in self.steps)


# IaC / container scan descriptors. Additive: a real scanner image runs these;
# absent the tool, the step is an honest ``not_run`` (never a silent pass). The
# cloud-prowler scan reuses the existing ``tfactory-runner-cloud`` image (agents.cloud).
SCAN_DESCRIPTORS: dict[str, dict] = {
    "tfsec": {
        "tool": "tfsec",
        "level": "VAL-0",
        "argv": ("tfsec", ".", "--no-color", "--soft-fail"),
        "detect": ("*.tf", "**/*.tf"),
        "description": "IaC static analysis for Terraform (CVE/misconfig).",
    },
    "trivy": {
        "tool": "trivy",
        "level": "VAL-0",
        # ``config`` = misconfiguration scanning (Terraform, Helm, k8s, Dockerfile,
        # CloudFormation). ``--skip-check-update`` uses trivy's embedded rego checks
        # so the scan is hermetic (no ghcr fetch); ``--exit-code 1`` fails the step
        # on a HIGH/CRITICAL misconfig so the gate can hold. Replaces checkov, whose
        # insecure ``ecdsa`` transitive dep aborts flake eval (see ``nix_env``).
        "argv": (
            "trivy",
            "config",
            ".",
            "--skip-check-update",
            "--quiet",
            "--severity",
            "HIGH,CRITICAL",
            "--exit-code",
            "1",
        ),
        "detect": (
            "*.tf",
            "**/*.tf",
            "**/Chart.yaml",
            "*/k8s/*.yml",
            "**/*.yaml",
            "**/kustomization.yml",
            "**/Kustomization",
        ),
        "description": "Multi-framework IaC misconfig scan (Terraform, Helm, k8s, CFN).",
    },
    "cloud-prowler": {
        "tool": "prowler",
        "level": "VAL-0",
        # The cloud lane (agents.cloud.runner) owns the live Docker/OCSF run; here
        # we only record the descriptor so the deploy lane can surface posture
        # scanning. Reused, not duplicated.
        "argv": ("prowler", "--list-checks"),
        "detect": ("*.tf", "**/*.tf"),
        "description": "Cloud posture scan via the shared tfactory-runner-cloud image.",
    },
}


# --------------------------------------------------------------------------- #
# Planning — which dry-run/scan steps apply to this change.
# --------------------------------------------------------------------------- #

# Dry-run command builders, keyed by the artifact they target. Each yields steps
# that are dry-run by construction (checked again by assert_dry_run before run).
_TERRAFORM_GLOBS = ("*.tf", "*.tf.json", "**/*.tf")
_HELM_GLOBS = ("**/Chart.yaml", "**/values.yaml")
# fnmatch: ``*`` crosses "/" and ``**`` is not special. Same rule as
# ``deploy_lane._discover_deploy_files`` (#2011).
_K8S_GLOBS = (
    "*/k8s/*.yaml",
    "*/k8s/*.yml",
    "**/*.k8s.yaml",
)
KUSTOMIZATIONS = ("kustomization.yaml", "kustomization.yml", "Kustomization")


def _matches(files: Iterable[str], globs: Iterable[str]) -> bool:
    fs = list(files)
    return any(
        fnmatch.fnmatch(f, g) or fnmatch.fnmatch("/" + f, g) for f in fs for g in globs
    )


def plan_deploy_steps(
    files: list[str], *, required_scans: Iterable[str] | None = None
) -> list[DeployStep]:
    """Assemble the dry-run + scan steps that apply to ``files``.

    ``required_scans`` (from the RFC-0013 ``deployment.required_scans`` policy)
    forces the named scans on even when their detect-globs don't match — the
    policy floor never gets relaxed away. Every assembled step is dry-run by
    construction; production applies are never produced.
    """
    steps: list[DeployStep] = []

    if _matches(files, _TERRAFORM_GLOBS):
        # OpenTofu (``tofu``) is the free, hermetic Terraform: it evaluates in the
        # per-task Nix flake (unlike unfree ``terraform``) and needs no cluster.
        # The steps run in one working dir (same Job / same cwd), so ``init``'s
        # ``.terraform/`` persists to ``validate`` and ``plan``. ``init
        # -backend=false`` skips backend config but still installs declared
        # providers; ``validate``/``plan`` never apply.
        steps.append(
            DeployStep(
                name="terraform-init",
                level="VAL-0",
                argv=("tofu", "init", "-backend=false", "-input=false", "-no-color"),
                tool="opentofu",
                kind="dry-run",
            )
        )
        steps.append(
            DeployStep(
                name="terraform-validate",
                level="VAL-0",
                argv=("tofu", "validate", "-no-color"),
                tool="opentofu",
                kind="dry-run",
            )
        )
        steps.append(
            DeployStep(
                name="terraform-plan",
                level="VAL-2",
                # -input=false + no -auto-approve: a plan never applies.
                argv=("tofu", "plan", "-input=false", "-lock=false", "-no-color"),
                tool="opentofu",
                kind="dry-run",
            )
        )

    if _matches(files, _HELM_GLOBS):
        steps.append(
            DeployStep(
                name="helm-template-kubeconform",
                level="VAL-2",
                argv=("helm", "template", "."),  # piped to kubeconform by the runner
                tool="helm",
                kind="dry-run",
            )
        )

    # `create --dry-run=server`, NOT `apply --dry-run=server` (Factory#569).
    # Measured on the live k3d API server: `apply` GETs every object first to
    # compute the merge patch, so it needs `get` on every kind in the
    # descriptor -- INCLUDING `secrets`, which is how the deploy SA ended up
    # able to read `factory-secrets`. `create --dry-run=server` POSTs straight
    # to the API with dryRun=All and needs `create` ALONE: the SA now reads
    # nothing at all. Both spellings already failed on a name that exists
    # (apply 403s for want of `patch`, create returns AlreadyExists), so this
    # loses no verdict -- see the issue for the impersonated measurements.
    # Point kubectl at the DETECTED manifest files, not `-f .`: the worktree
    # root holds no manifests when they live under k8s/ (kubectl -f . reads
    # only root-level files → "error reading [.]"), and `-f . -R` would sweep
    # in unrelated yaml (mkdocs.yml, CI workflows) that fail server-dry-run.
    # Kustomizations and chart files are no manifests: a folder is built (`-k`),
    # a chart has its own step (#2015).
    targets: list[tuple[str, ...]] = []
    not_manifests = (*KUSTOMIZATIONS, "Chart.yaml", "values.yaml")
    manifests = [
        f
        for f in files
        if _matches([f], _K8S_GLOBS) and PurePosixPath(f).name not in not_manifests
    ]
    if manifests:
        targets.append(tuple(arg for f in manifests for arg in ("-f", f)))
    folders = [
        PurePosixPath(f).parent
        for f in files
        if PurePosixPath(f).name in KUSTOMIZATIONS
    ]
    # "./": a folder called like a verb (`patch`) must not reach assert_dry_run bare.
    targets += [("-k", f"./{folder}") for folder in dict.fromkeys(folders)]
    for target in targets:
        steps.append(
            DeployStep(
                name="kubectl-create-dry-run",
                level="VAL-2",
                argv=("kubectl", "create", "--dry-run=server", *target),
                tool="kubectl",
                kind="dry-run",
            )
        )

    # Scans: matched by glob, OR forced by the policy's required_scans floor.
    forced = {s.strip().lower() for s in (required_scans or [])}
    # Map RFC-0013 scan names onto the concrete scanners we run.
    _scan_aliases = {
        "iac-scan": ("tfsec", "trivy"),
        "sast": ("trivy",),
        "secret-scan": (),  # handled by a dedicated lane, not assembled here
        "dependency-audit": (),
    }
    forced_tools: set[str] = set()
    for f in forced:
        forced_tools.update(_scan_aliases.get(f, (f,)))

    for scan_name, desc in SCAN_DESCRIPTORS.items():
        glob_hit = _matches(files, desc["detect"])
        if glob_hit or scan_name in forced_tools:
            steps.append(
                DeployStep(
                    name=scan_name,
                    level=str(desc["level"]),
                    argv=tuple(desc["argv"]),
                    tool=str(desc["tool"]),
                    kind="scan",
                    optional=scan_name not in forced_tools,
                )
            )

    # Defence-in-depth: every assembled step must be dry-run.
    for s in steps:
        assert_dry_run(s.argv)
    return steps


# --------------------------------------------------------------------------- #
# Running the lane.
# --------------------------------------------------------------------------- #


def _default_run_fn(
    argv: tuple[str, ...],
) -> StepResult:  # pragma: no cover - shells out
    """Live runner: shell out to the tool. Unit tests inject a fake instead."""
    proc = subprocess.run(  # noqa: S603 - argv is assembled from fixed descriptors
        list(argv), capture_output=True, text=True, timeout=900, check=False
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


# Answers of ``kubectl create --dry-run=server`` about the test cluster, not about the
# manifest (#2015). Whole lines only: a rejection quotes values of the manifest.
_FROM = r'(error when creating "[^"]*": )?'
_ESCALATION = re.compile(
    rf"Error from server \(Forbidden\): {_FROM}"
    r"(cluster)?(role|rolebinding)s\.rbac\.authorization\.k8s\.io "
    r'"[^"]*" is forbidden: user "[^"]*" \(groups=\[[^\]]*\]\) is attempting to grant '
    r"RBAC permissions not currently held:"
)
_ESCALATION_RULE = re.compile(
    r"\{(APIGroups|NonResourceURLs):.*\}(; resolution errors: .*)?"
)
_UNKNOWN_KIND = re.compile(
    r'(error: )?resource mapping not found for name: "[^"]*" namespace: "[^"]*" from '
    r'"[^"]*": no matches for kind "[^"]*" in version "(?P<group>[^"/]+)/[^"]*"'
)
_CLUSTER_ANSWERS = (
    _ESCALATION,
    re.compile(r"Error from server \(AlreadyExists\): .*"),
    re.compile(
        rf'Error from server \(Forbidden\): {_FROM}[\w.-]+( "[^"]*")? is forbidden: '
        r'User "[^"]*" cannot create resource "[^"]*" in API group "[^"]*"'
        r'( in the namespace "[^"]*"| at the cluster scope)'
    ),
    re.compile(rf'Error from server \(NotFound\): {_FROM}namespaces "[^"]*" not found'),
    re.compile(
        r'(error: )?the namespace from the provided object "[^"]*" does not match the '
        r'namespace "[^"]*"\..*'
    ),
    re.compile(
        r'(error: )?error validating "[^"]*": error validating data: failed to download '
        r'openapi: Get "[^"]*": (dial tcp|net/http: ).*'
    ),
    re.compile(
        r"(error: )?(Unable to connect to the server: |The connection to the server ).*"
    ),
)
_NOT_AN_ERROR = re.compile(
    r"\s*|ensure CRDs are installed first|Warning: .*"
    r"|\S+ created \(server dry run\)"
)
# Groups with a dot that every API server has: an unknown kind there is a typing error.
_BUILT_IN_GROUPS = frozenset(
    {
        "admissionregistration.k8s.io",
        "apiextensions.k8s.io",
        "apiregistration.k8s.io",
        "authentication.k8s.io",
        "authorization.k8s.io",
        "certificates.k8s.io",
        "coordination.k8s.io",
        "discovery.k8s.io",
        "events.k8s.io",
        "flowcontrol.apiserver.k8s.io",
        "internal.apiserver.k8s.io",
        "networking.k8s.io",
        "node.k8s.io",
        "rbac.authorization.k8s.io",
        "resource.k8s.io",
        "scheduling.k8s.io",
        "storage.k8s.io",
        "storagemigration.k8s.io",
    }
)


def _is_cluster_answer(line: str) -> bool:
    if unknown := _UNKNOWN_KIND.fullmatch(line):
        group = unknown["group"]
        return "." in group and group not in _BUILT_IN_GROUPS
    return any(pattern.fullmatch(line) for pattern in _CLUSTER_ANSWERS)


def cluster_answer(output: str) -> str | None:
    """The answers of the test cluster in ``output``, or ``None`` when any other error
    line is there or no answer is: then the manifest may be the cause."""
    answers: list[str] = []
    in_rules = False  # the lines after an escalation refusal list the missing rules
    for line in output.splitlines():
        if in_rules and _ESCALATION_RULE.fullmatch(line):
            continue
        in_rules = _ESCALATION.fullmatch(line) is not None
        if _NOT_AN_ERROR.fullmatch(line):
            continue
        if not _is_cluster_answer(line):
            return None
        answers.append(line)
    return "; ".join(answers)[:500] or None


def run_deploy_lane(
    files: list[str],
    *,
    required_scans: Iterable[str] | None = None,
    target_level: str = "VAL-2",
    run_fn: Callable[[tuple[str, ...]], StepResult] | None = None,
    tool_available: Callable[[str], bool] | None = None,
) -> DeployLaneResult:
    """Run the DRY-RUN deploy lane and return steps + an honest VAL block.

    ``run_fn(argv)`` executes one step (injected in tests; defaults to a real
    subprocess). ``tool_available(tool)`` decides whether a step's tool is present
    (defaults to :func:`shutil.which`). A step whose tool is absent is an honest
    ``not_run`` with a reason — never a silent pass. The returned
    ``verification`` block is gate-normalized so it can never overclaim, and it
    caps at the dry-run ceiling (no VAL-4 is ever produced).
    """
    runner = run_fn or _default_run_fn
    have = tool_available or (lambda t: shutil.which(t) is not None)

    steps = plan_deploy_steps(files, required_scans=required_scans)
    results: list[StepResult] = []
    notes: list[str] = []

    for step in steps:
        # Guard again at the edge — a real apply must never reach the runner.
        assert_dry_run(step.argv)
        if not have(step.tool):
            reason = f"tool {step.tool!r} not available in the runner"
            results.append(
                StepResult(
                    name=step.name,
                    level=step.level,
                    status="not_run",
                    reason=reason,
                )
            )
            if step.optional:
                notes.append(f"{step.name}: skipped ({reason})")
            continue
        res = runner(step.argv)
        if (
            step.tool == "kubectl"
            and res.status == "failed"
            and res.returncode == 1  # not a signal or a timeout: its output may be cut
            and (answer := cluster_answer(res.output))
        ):
            res = replace(res, status="not_run", reason=answer)
        # Normalize the result to carry the step's identity/level (run_fn may not know it).
        results.append(
            StepResult(
                name=step.name,
                level=step.level,
                status=res.status,
                returncode=res.returncode,
                reason=res.reason if res.status != "passed" else None,
                output=res.output,
            )
        )

    # One kubectl step without an answer: the others prove only a part of the manifests.
    dry_run = "kubectl-create-dry-run"
    if any(r.name == dry_run and r.status == "not_run" for r in results):
        reason = "another kubectl dry run got no answer"
        results = [
            replace(r, status="not_run", reason=reason)
            if r.name == dry_run and r.status == "passed"
            else r
            for r in results
        ]

    verification = build_deploy_verification(results, target_level=target_level)
    return DeployLaneResult(steps=results, verification=verification, notes=notes)


# --------------------------------------------------------------------------- #
# Honest VAL mapping (gate-normalized).
# --------------------------------------------------------------------------- #

# Only dry-run levels are reachable autonomously. There is deliberately NO VAL-3
# (ephemeral apply) or VAL-4 (production apply) rung produced here.
_DEPLOY_LADDER = ("VAL-0", "VAL-2")


def _aggregate(statuses: list[str]) -> str:
    """Aggregate a level's step statuses: failed if any failed; passed if any
    passed and none failed; else not_run (no step at this level ran)."""
    if not statuses:
        return "not_run"
    if any(s == "failed" for s in statuses):
        return "failed"
    if any(s == "passed" for s in statuses):
        return "passed"
    return "not_run"


def build_deploy_verification(
    results: list[StepResult], *, target_level: str = "VAL-2"
) -> dict:
    """Map step results onto an honest RFC-0006 deploy VAL block.

    Produces VAL-0 (lint/scan) and VAL-2 (dry-run) rungs only, then hands the
    block to the vendored never-overclaim gate which recomputes ``achieved_level``
    from what truly ran (a failed lower level caps the ceiling; an absent level is
    an honest ``not_run``). VAL-3/VAL-4 are intentionally never produced — an
    ephemeral or production apply is out of the autonomous ladder (RFC-0013).
    """
    by_level: dict[str, list[str]] = {}
    reasons: dict[str, list[str]] = {}
    for r in results:
        by_level.setdefault(r.level, []).append(r.status)
        if r.status != "passed" and r.reason:
            reasons.setdefault(r.level, []).append(f"{r.name}: {r.reason}")

    levels: list[dict] = []
    for lvl in _DEPLOY_LADDER:
        status = _aggregate(by_level.get(lvl, []))
        entry: dict = {"level": lvl, "status": status}
        if status != "passed":
            why = "; ".join(reasons.get(lvl, [])) or (
                f"no {'lint/scan' if lvl == 'VAL-0' else 'dry-run'} step ran in this deploy lane"
            )
            entry["reason"] = why
            if status == "not_run" and lvl == "VAL-2":
                entry["risk"] = "deploy dry-run not exercised; ship behaviour unproven"
        levels.append(entry)

    # Production apply is never reachable autonomously — record it as an explicit,
    # honest gap so a reader sees the policy, not silence.
    levels.append(
        {
            "level": "VAL-4",
            "status": "not_run",
            "reason": "production apply is never run autonomously (RFC-0013); held "
            "behind the human-approval system gate",
            "risk": "real production rollout is unverified by design",
        }
    )

    # Cap the declared target at the dry-run ceiling — the lane never targets prod.
    capped_target = target_level if target_level in _DEPLOY_LADDER else "VAL-2"
    block = {
        "target_level": capped_target,
        "achieved_level": capped_target,  # gate recomputes the truth below
        "levels": levels,
        "mode": "dry-run",  # RFC-0013 deploy_verification.mode
    }
    return normalize_verification(block)

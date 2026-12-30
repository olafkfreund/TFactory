"""Tests for the RFC-0013 DRY-RUN deploy lane (#446).

The deploy lane proves a change *would* ship via dry-run tooling only; it never
applies anything to a real environment. These tests inject a fake runner so they
exercise the full assembly + honest-VAL mapping without any real tool installed.
"""

from __future__ import annotations

import pytest
from tools.runners.deploy_runner import (
    ProductionApplyError,
    StepResult,
    assert_dry_run,
    build_deploy_verification,
    cluster_answer,
    plan_deploy_steps,
    run_deploy_lane,
)
from tools.runners.lane_dispatch import (
    DEPLOY_LANE,
    dispatch_deploy_lane,
    is_lane_lit,
)

# ── production guard ────────────────────────────────────────────────────


def test_assert_dry_run_allows_plan_and_dry_run_flags():
    assert_dry_run(("terraform", "plan", "-input=false"))
    assert_dry_run(("kubectl", "apply", "--dry-run=server", "-f", "."))
    assert_dry_run(("kubectl", "create", "--dry-run=server", "-f", "."))
    assert_dry_run(("helm", "template", "."))
    assert_dry_run(("terraform", "validate"))


def test_assert_dry_run_allows_the_real_lane_spellings():
    """Every argv the lane actually assembles must still pass the guard.

    This is the other half of the #953 review fix: `plan`/`template`/`validate`
    were removed from the dry-run set, so pin the real commands rather than
    trusting that removal was safe. They pass because they carry no effectful
    token at all -- not because a subcommand name waved them through.
    """
    for argv in (
        ("tofu", "init", "-backend=false", "-input=false", "-no-color"),
        ("tofu", "validate", "-no-color"),
        ("tofu", "plan", "-input=false", "-lock=false", "-no-color"),
        ("helm", "template", "."),
        ("kubectl", "create", "--dry-run=server", "-f", "k8s/deploy.yaml"),
        ("tfsec", ".", "--no-color", "--soft-fail"),
        ("trivy", "config", ".", "--skip-check-update", "--quiet"),
        ("prowler", "--list-checks"),
    ):
        assert_dry_run(argv)  # must not raise


def test_assert_dry_run_rejects_a_filename_that_looks_like_a_subcommand():
    """#953 review: `plan`/`template`/`validate` were bare SUBCOMMANDS in the
    dry-run set, so any token equal to one satisfied the check. A file named
    `plan` -- entirely plausible in a planning pipeline -- turned a real
    `kubectl create` into an accepted step. The set now holds FLAGS only."""
    for argv in (
        ("kubectl", "create", "-f", "plan"),
        ("kubectl", "create", "-f", "template"),
        ("kubectl", "create", "-f", "validate"),
        ("kubectl", "apply", "-f", "plan"),
        ("terraform", "apply", "plan"),
    ):
        with pytest.raises(ProductionApplyError):
            assert_dry_run(argv)


def test_assert_dry_run_rejects_dry_run_none():
    """`--dry-run=none` is kubectl's "actually do it" value. The old
    startswith("--dry-run") match accepted it, and =false, as dry-runs."""
    for argv in (
        ("kubectl", "create", "--dry-run=none", "-f", "k8s/"),
        ("kubectl", "apply", "--dry-run=false", "-f", "k8s/"),
    ):
        with pytest.raises(ProductionApplyError):
            assert_dry_run(argv)


def test_assert_dry_run_rejects_real_applies():
    for argv in (
        ("terraform", "apply", "-auto-approve"),
        ("terraform", "destroy"),
        ("helm", "upgrade", "rel", "."),
        ("helm", "install", "rel", "."),
        ("kubectl", "rollout", "restart", "deploy/x"),
        ("argocd", "app", "sync", "x"),
        # Factory#569: the k8s rung runs `kubectl create --dry-run=server`, so a
        # create WITHOUT the flag has to be refused -- otherwise dropping the
        # flag turns the lane into a real write. Same for its sibling verbs.
        ("kubectl", "create", "-f", "k8s/"),
        ("kubectl", "delete", "-f", "k8s/"),
        ("kubectl", "replace", "-f", "k8s/"),
        ("kubectl", "patch", "deploy/x", "-p", "{}"),
    ):
        with pytest.raises(ProductionApplyError):
            assert_dry_run(argv)


def test_plan_never_assembles_a_production_apply():
    # No matter the inputs, every assembled step is dry-run (asserted internally).
    steps = plan_deploy_steps(
        ["main.tf", "k8s/deploy.yaml", "charts/app/Chart.yaml"],
        required_scans=["iac-scan", "sast"],
    )
    for s in steps:
        assert_dry_run(s.argv)  # would raise if any apply slipped in
    names = {s.name for s in steps}
    assert "terraform-plan" in names
    assert "kubectl-create-dry-run" in names


# ── step planning ───────────────────────────────────────────────────────


def test_terraform_change_plans_validate_and_plan():
    steps = plan_deploy_steps(["infra/main.tf"])
    names = [s.name for s in steps]
    assert "terraform-validate" in names
    assert "terraform-plan" in names
    plan = next(s for s in steps if s.name == "terraform-plan")
    assert plan.level == "VAL-2"
    # terraform plan must never auto-approve / apply
    assert "apply" not in plan.argv and "-auto-approve" not in plan.argv


def test_helm_chart_plans_template_and_no_kubectl_step():
    """Chart files are no manifests, also below ``k8s/`` (#2015)."""
    for chart in ("deploy/charts/app", "k8s/app"):
        steps = plan_deploy_steps([f"{chart}/Chart.yaml", f"{chart}/values.yaml"])
        assert "helm-template-kubeconform" in {s.name for s in steps}
        assert not [s for s in steps if s.tool == "kubectl"]


def _kubectl_targets(files):
    steps = [s for s in plan_deploy_steps(files) if s.tool == "kubectl"]
    assert {(s.name, s.level) for s in steps} <= {("kubectl-create-dry-run", "VAL-2")}
    assert {s.argv[:3] for s in steps} <= {("kubectl", "create", "--dry-run=server")}
    return [s.argv[3:] for s in steps]


def test_each_kustomize_folder_gets_its_own_step():
    assert _kubectl_targets(
        [
            "Kustomization",
            "patch/kustomization.yml",
            "k8s/app/kustomization.yaml",
            "k8s/app/Kustomization",
            "k8s/web.yaml",
            "k8s/db.yml",
        ]
    ) == [
        ("-f", "k8s/web.yaml", "-f", "k8s/db.yml"),
        ("-k", "./."),
        ("-k", "./patch"),
        ("-k", "./k8s/app"),
    ]


@pytest.mark.parametrize("name", ["kustomization.yml", "Kustomization"])
def test_kustomization_alone_keeps_the_trivy_scan(name):
    for path in (name, f"deploy/{name}"):
        assert "trivy" in {s.name for s in plan_deploy_steps([path])}


def test_required_scans_force_scanners_even_without_glob_match():
    # No .tf files, but the policy demands an IaC scan -> forced on.
    steps = plan_deploy_steps(["app/Chart.yaml"], required_scans=["iac-scan"])
    names = {s.name for s in steps}
    assert "tfsec" in names or "trivy" in names
    forced = [s for s in steps if s.name in ("tfsec", "trivy")]
    assert any(not s.optional for s in forced), "forced scans must be non-optional"


def test_no_deploy_files_yields_no_steps():
    assert plan_deploy_steps(["README.md", "src/app.py"]) == []


# ── running the lane (injected runner) ──────────────────────────────────


def _ok(_argv):
    return StepResult(name="x", level="VAL-0", status="passed", returncode=0)


def _fail(_argv):
    return StepResult(
        name="x", level="VAL-0", status="failed", returncode=1, reason="boom"
    )


def test_run_deploy_lane_all_pass_reaches_dry_run_ceiling():
    res = run_deploy_lane(
        ["main.tf"],
        run_fn=_ok,
        tool_available=lambda _t: True,
    )
    assert res.ok is True
    block = res.verification
    # terraform-plan is VAL-2 and passed -> achieved VAL-2 (the dry-run ceiling).
    assert block["achieved_level"] == "VAL-2"
    # The lane NEVER claims a production apply.
    val4 = next(lvl for lvl in block["levels"] if lvl["level"] == "VAL-4")
    assert val4["status"] == "not_run"
    assert "never run autonomously" in val4["reason"]


def test_run_deploy_lane_failure_caps_the_level():
    res = run_deploy_lane(
        ["main.tf"],
        run_fn=_fail,
        tool_available=lambda _t: True,
    )
    assert res.ok is False
    # A failed VAL-2 step caps the achieved level back down (gate recomputes truth).
    assert res.verification["achieved_level"] in ("VAL-0",)


def test_missing_tool_is_honest_not_run_not_a_silent_pass():
    res = run_deploy_lane(
        ["main.tf"],
        run_fn=_ok,
        tool_available=lambda _t: False,  # nothing installed
    )
    statuses = {s.name: s.status for s in res.steps}
    assert all(v == "not_run" for v in statuses.values())
    assert all(s.reason for s in res.steps if s.status == "not_run")
    # With nothing run, the block is honestly not verified beyond static.
    assert res.verification["achieved_level"] == "VAL-0"


def test_build_deploy_verification_never_overclaims_target():
    # Even if a caller asks for VAL-4, the deploy lane caps at the dry-run ceiling.
    block = build_deploy_verification(
        [StepResult(name="terraform-plan", level="VAL-2", status="passed")],
        target_level="VAL-4",
    )
    assert block["target_level"] in ("VAL-2",)
    assert block.get("mode") == "dry-run"
    assert "VAL-4" not in {
        lvl["level"] for lvl in block["levels"] if lvl["status"] == "passed"
    }


# ── dispatch integration ────────────────────────────────────────────────


def test_deploy_lane_is_lit():
    assert is_lane_lit(DEPLOY_LANE) is True


def test_dispatch_deploy_lane_returns_steps_and_verification():
    result = dispatch_deploy_lane(
        files=["main.tf"],
        run_fn=_ok,
        tool_available=lambda _t: True,
    )
    assert result.lane == DEPLOY_LANE
    assert result.runner_used == "deploy"
    assert result.deploy_result is not None
    assert result.deploy_result.verification["achieved_level"] == "VAL-2"


@pytest.mark.parametrize(
    "path",
    [
        "k8s/deploy.yaml",
        "k8s/deploy.yml",
        "k8s/base/deploy.yaml",
        "k8s/a/b/deploy.yaml",
        "app/k8s/deploy.yaml",
    ],
)
def test_manifest_below_k8s_gets_the_dry_run(path):
    """At any depth, as ``_discover_deploy_files`` finds them (#2011)."""
    steps = plan_deploy_steps([path])
    kubectl = [s.argv for s in steps if s.name == "kubectl-create-dry-run"]
    assert kubectl == [("kubectl", "create", "--dry-run=server", "-f", path)]
    assert "trivy" in [s.name for s in steps]


@pytest.mark.parametrize("path", ["mkdocs.yml", "docs/k8s.yaml", "myk8s/a.yaml"])
def test_other_yaml_gets_no_dry_run(path):
    assert not [s for s in plan_deploy_steps([path]) if s.tool == "kubectl"]


def test_kubectl_step_targets_detected_manifests_not_dot():
    """kubectl create --dry-run=server points at the DETECTED k8s files, not `-f .`
    (which reads only the worktree root and errors on nested manifests, #603)."""
    from tools.runners.deploy_runner import plan_deploy_steps

    steps = plan_deploy_steps(["k8s/base/deploy.yaml", "k8s/base/svc.yaml"])
    kubectl = next(s for s in steps if s.name == "kubectl-create-dry-run")
    # `create`, not `apply` (Factory#569): apply GETs each object to build the
    # merge patch, which forces `get secrets` onto the deploy SA's Role. create
    # POSTs with dryRun=All and needs `create` alone -- the SA reads nothing.
    assert kubectl.argv == (
        "kubectl",
        "create",
        "--dry-run=server",
        "-f",
        "k8s/base/deploy.yaml",
        "-f",
        "k8s/base/svc.yaml",
    )
    assert "apply" not in kubectl.argv  # apply would re-require namespace-wide get
    assert "." not in kubectl.argv  # never the bare-root read


# ── answers of the test cluster (#2015) ─────────────────────────────────

_SA = "system:serviceaccount:factory:d"
_EXISTS = (
    'Error from server (AlreadyExists): error when creating "a.yaml": '
    'configmaps "a" already exists'
)
_ESCALATION = (
    'Error from server (Forbidden): error when creating "r.yaml": '
    f'roles.rbac.authorization.k8s.io "r" is forbidden: user "{_SA}" '
    '(groups=["system:serviceaccounts" "system:authenticated"]) is attempting to '
    "grant RBAC permissions not currently held:"
)
_RULE = '{APIGroups:[""], Resources:["secrets"], Verbs:["get"]}'
_NO_OPENAPI = (
    'error validating "a.yaml": error validating data: failed to download openapi: '
    'Get "https://127.0.0.1:1/openapi/v2?timeout=32s": dial tcp 127.0.0.1:1: connect: '
    "connection refused; if you choose to ignore these errors, turn validation off "
    "with --validate=false"
)
_INVALID = 'The Deployment "a" is invalid: spec.selector: Required value'


def _no_match(version: str) -> str:
    return (
        'error: resource mapping not found for name: "a" namespace: "" from "a.yaml": '
        f'no matches for kind "Foo" in version "{version}"\n'
        "ensure CRDs are installed first"
    )


def _kubectl_step(output: str, returncode: int | None = 1) -> StepResult:
    res = run_deploy_lane(
        ["k8s/a.yaml"],
        run_fn=lambda argv: (
            StepResult("x", "VAL-2", "failed", returncode, "exit 1", output)
            if argv[0] == "kubectl"
            else _ok(argv)
        ),
        tool_available=lambda _t: True,
    )
    return next(s for s in res.steps if s.name == "kubectl-create-dry-run")


@pytest.mark.parametrize(
    "answer",
    [
        _EXISTS,
        (
            f'Error from server (Forbidden): error when creating "a.yaml": deployments.apps '
            f'is forbidden: User "{_SA}" cannot create resource "deployments" in API group '
            '"apps" in the namespace "factory"'
        ),
        (
            f'Error from server (Forbidden): namespaces "a" is forbidden: User "{_SA}" cannot '
            'create resource "namespaces" in API group "" at the cluster scope'
        ),
        f"{_ESCALATION}\n{_RULE}\n{_RULE}; resolution errors: [x]",
        (
            'Error from server (NotFound): error when creating "a.yaml": namespaces "a" not '
            "found"
        ),
        (
            'error: the namespace from the provided object "a" does not match the namespace '
            "\"factory\". You must pass '--namespace=a' to perform this operation."
        ),
        f"error: {_NO_OPENAPI}",
        _NO_OPENAPI,
        "Unable to connect to the server: dial tcp: lookup kubernetes: no such host",
        (
            "The connection to the server 127.0.0.1:1 was refused - did you specify the "
            "right host or port?"
        ),
        _no_match("example.com/v1"),
    ],
)
def test_answer_of_the_cluster_is_not_run_with_the_answer(answer):
    step = _kubectl_step(
        f"Warning: old API\n\nconfigmap/b created (server dry run)\n{answer}\n"
    )
    assert step.status == "not_run"
    assert step.reason.startswith(answer.splitlines()[0][:400])
    assert "created" not in step.reason and "APIGroups" not in step.reason


def test_answers_are_joined_and_cut():
    assert _kubectl_step(f"{_EXISTS}\n{_EXISTS}").reason == f"{_EXISTS}; {_EXISTS}"
    assert len(_kubectl_step("\n".join([_EXISTS] * 20)).reason) == 500


@pytest.mark.parametrize(
    "output",
    [
        _INVALID,
        f"{_EXISTS}\n{_INVALID}",
        f'{_EXISTS}\nThe Deployment "a" is invalid: \n* spec.selector: Required value',
        f"{_EXISTS}\n* spec.selector: Required value",
        (
            'Error from server (Forbidden): error when creating "a.yaml": pods "a" is '
            'forbidden: violates PodSecurity "restricted:latest": privileged'
        ),
        (
            'Error from server (Forbidden): error when creating "a.yaml": pods "a" is '
            "forbidden: exceeded quota: q, requested: cpu=2, used: cpu=1, limited: cpu=2"
        ),
        (
            'Error from server (Forbidden): error when creating "a.yaml": admission webhook '
            '"w" denied the request: configmaps is forbidden: User "x" cannot create resource '
            '"configmaps" in API group "" in the namespace "factory"'
        ),
        _no_match("v1"),
        _no_match("apps/v1"),
        _no_match("networking.k8s.io/v1"),
        _RULE,
        f"{_EXISTS}\n{_RULE}",
        f"{_ESCALATION}\n{_EXISTS}\n{_RULE}",
        "configmap/b created (server dry run)",
        "",
    ],
)
def test_rejected_or_unclear_manifest_stays_failed(output):
    step = _kubectl_step(output)
    assert (step.status, step.reason) == ("failed", "exit 1")


@pytest.mark.parametrize("returncode", [None, 137, 124, -9])
def test_answer_without_a_normal_error_exit_stays_failed(returncode):
    assert _kubectl_step(_EXISTS, returncode=returncode).status == "failed"


def test_answer_in_another_tool_stays_failed():
    res = run_deploy_lane(
        ["main.tf"],
        run_fn=lambda _a: StepResult("x", "VAL-0", "failed", 1, "exit 1", _EXISTS),
        tool_available=lambda _t: True,
    )
    assert {s.status for s in res.steps} == {"failed"}


def test_passed_kubectl_step_does_not_hide_one_without_an_answer(monkeypatch):
    from tools.runners import deploy_runner

    steps = [
        deploy_runner.DeployStep(
            "kubectl-create-dry-run",
            "VAL-2",
            ("kubectl", "create", "--dry-run=server", "-f", name),
            "kubectl",
            "dry-run",
        )
        for name in ("good.yaml", "a.yaml")
    ]
    monkeypatch.setattr(deploy_runner, "plan_deploy_steps", lambda *_a, **_k: steps)

    res = run_deploy_lane(
        [],
        run_fn=lambda argv: (
            _ok(argv)
            if argv[-1] == "good.yaml"
            else StepResult("x", "VAL-2", "failed", 1, "exit 1", _EXISTS)
        ),
        tool_available=lambda _t: True,
    )

    assert [(s.status, s.reason) for s in res.steps] == [
        ("not_run", "another kubectl dry run got no answer"),
        ("not_run", _EXISTS),
    ]
    assert res.verification["achieved_level"] != "VAL-2"


# Answers of a real API server (Kubernetes with the dry-run account, 2026-12-30).
@pytest.mark.parametrize(
    ("output", "about_cluster"),
    [
        pytest.param(
            'error: resource mapping not found for name: "" namespace: "" from "kus'
            'tomization.yaml": no matches for kind "Kustomization" in version "kust'
            'omize.config.k8s.io/v1beta1"\n'
            "ensure CRDs are installed first",
            True,
            id="kustomization",
        ),
        pytest.param(
            'The Deployment "trial-2015" is invalid: \n'
            "* spec.selector: Required value\n"
            "* spec.template.metadata.labels: Invalid value: null: `selector` does "
            "not match template `labels`\n"
            "* spec.template.spec.containers: Required value",
            False,
            id="patch",
        ),
        pytest.param(
            'Error from server (Forbidden): error when creating "othernamespace.yam'
            'l": configmaps is forbidden: User "system:serviceaccount:factory:tfact'
            'ory-deploy-dryrun" cannot create resource "configmaps" in API group ""'
            ' in the namespace "trial-2015-other"',
            True,
            id="othernamespace",
        ),
        pytest.param(
            'Error from server (Forbidden): error when creating "namespace.yaml": n'
            'amespaces is forbidden: User "system:serviceaccount:factory:tfactory-d'
            'eploy-dryrun" cannot create resource "namespaces" in API group "" at t'
            "he cluster scope",
            True,
            id="namespace",
        ),
        pytest.param(
            'Error from server (AlreadyExists): error when creating "exists.yaml": '
            'configmaps "argocd-drift-script" already exists',
            True,
            id="exists",
        ),
        pytest.param(
            'error: resource mapping not found for name: "trial-2015" namespace: ""'
            ' from "nocrd.yaml": no matches for kind "ServiceMonitor" in version "m'
            'onitoring.coreos.com/v1"\n'
            "ensure CRDs are installed first",
            True,
            id="nocrd",
        ),
        pytest.param(
            'error: error validating "chart.yaml": error validating data: kind not '
            "set; if you choose to ignore these errors, turn validation off with --"
            "validate=false",
            False,
            id="chart",
        ),
        pytest.param(
            'Error from server (AlreadyExists): error when creating "rejected_and_e'
            'xists.yaml": configmaps "argocd-drift-script" already exists\n'
            'Error from server (Invalid): error when creating "rejected_and_exists.'
            'yaml": ConfigMap "Not_A_Valid_Name" is invalid: metadata.name: Invalid'
            ' value: "Not_A_Valid_Name": a lowercase RFC 1123 subdomain must consis'
            "t of lower case alphanumeric characters, '-' or '.', and must start an"
            "d end with an alphanumeric character (e.g. 'example.com', regex used f"
            "or validation is '[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.[a-z0-9]([-a-z0-9]*["
            "a-z0-9])?)*')",
            False,
            id="rejected_and_exists",
        ),
        pytest.param(
            "configmap/trial-2015-never-created created (server dry run)\n"
            'Error from server (AlreadyExists): error when creating "exists_and_ok.'
            'yaml": configmaps "argocd-drift-script" already exists',
            True,
            id="exists_and_ok",
        ),
        pytest.param(
            'Error from server (Forbidden): error when creating "role.yaml": roles.'
            'rbac.authorization.k8s.io "trial-2015" is forbidden: user "system:serv'
            'iceaccount:factory:tfactory-deploy-dryrun" (groups=["system:serviceacc'
            'ounts" "system:serviceaccounts:factory" "system:authenticated"]) is at'
            "tempting to grant RBAC permissions not currently held:\n"
            '{APIGroups:[""], Resources:["secrets"], Verbs:["get" "list"]}\n'
            '{APIGroups:["apps"], Resources:["deployments"], Verbs:["delete"]}',
            True,
            id="role",
        ),
        pytest.param(
            'Error from server (Forbidden): error when creating "clusterrole.yaml":'
            ' clusterroles.rbac.authorization.k8s.io is forbidden: User "system:ser'
            'viceaccount:factory:tfactory-deploy-dryrun" cannot create resource "cl'
            'usterroles" in API group "rbac.authorization.k8s.io" at the cluster sc'
            "ope",
            True,
            id="clusterrole",
        ),
        pytest.param(
            'error: resource mapping not found for name: "trial-2015" namespace: ""'
            ' from "typo_builtin.yaml": no matches for kind "Ingress" in version "n'
            'etworking.k8s.io/v9"\n'
            "ensure CRDs are installed first",
            False,
            id="typo_builtin",
        ),
        pytest.param(
            'Error from server (BadRequest): error when creating "badfield.yaml": S'
            'ervice in version "v1" cannot be handled as a Service: strict decoding'
            ' error: unknown field "spec.portz"',
            False,
            id="badfield",
        ),
    ],
)
def test_real_answers_of_an_api_server(output: str, about_cluster: bool) -> None:
    assert (cluster_answer(output) is not None) is about_cluster

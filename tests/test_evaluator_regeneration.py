"""Exercise evaluator regeneration with local verdict files and stubbed sessions."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import confidence, evaluator, gen_functional, regeneration
from agents.mutate_probe import MutationVerdict
from agents.stability_runner import StabilityVerdict

AC = "Return items in the order they were added"
OTHER_AC = "Reject malformed input with a validation error"


def _row(test_id, verdict="reject", quote=None):
    row = {
        "test_id": test_id,
        "test_file": f"tests/test_{test_id}.py",
        "verdict": verdict,
        "reasons": ["original expectation contradicts criterion"],
        "signals_summary": {"stability": "stable", "mutation": "killed"},
        "semantic_relevance": "high",
    }
    if quote is not None:
        row["spec_contradiction"] = {"criterion": quote}
    return row


def _bundle(test_id, path, stability, mutation, failure_kind=None, mutation_step=True):
    return evaluator.EvaluatorSignals(
        test_id,
        path,
        target="module.py",
        rationale=AC,
        stability=SimpleNamespace(verdict=stability, failure_kind=failure_kind),
        mutation=SimpleNamespace(verdict=mutation) if mutation is not None else None,
        mutation_step=mutation_step,
    )


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    state = SimpleNamespace(
        ids=["original"],
        accepted=[],
        flagged=[],
        lane="unit",
        verdict="reject",
        votes=3,
        quotes=[None, None, None],
        crashed_first=None,
        second_verdict="accept",
        second_quotes=[None, None, None],
        second_judged=True,
        second_failure_kind=None,
        phase_split=False,
        extra_ac=None,
        crashed_second=0,
        stability=StabilityVerdict.STABLE,
        assertion_failure=False,
        second_stability=StabilityVerdict.STABLE,
        second_mutation=MutationVerdict.KILLED,
        failure=None,
        calls=[],
        attempts=[],
        built=[],
        replacement_bundles=[],
        heads=[],
        checkout_edit=None,
        stage_replacement=False,
    )
    spec = tmp_path / "spec"
    project = tmp_path / "project"
    findings = spec / "findings"
    findings.mkdir(parents=True)
    (spec / "tests").mkdir()
    project.mkdir()
    git = ["git", "-C", str(project)]
    subprocess.run([*git, "init", "-q", "--template="], check=True)
    (project / "product.py").write_text("# committed product")
    subprocess.run([*git, "add", "product.py"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qm",
            "fixture",
            "--no-gpg-sign",
        ],
        check=True,
    )
    verdicts = findings / "verdicts.json"
    state.findings = findings
    state.spec = spec
    state.project = project
    state.verdicts = verdicts
    monkeypatch.setenv("TFACTORY_AUTO_TRIAGE", "0")

    original_attribution = evaluator._apply_lane_attribution
    original_enrichment = confidence.enrich_verdicts

    def capture_first(spec_dir, verdicts_path):
        original_attribution(spec_dir, verdicts_path)
        state.first = verdicts_path.read_bytes()

    def enrich(doc, *args):
        if state.failure == "enrich" and state.built:
            raise RuntimeError("second enrichment failed")
        return original_enrichment(doc, *args)

    def git_head(project_dir):
        assert project_dir == project
        state.heads.append(project_dir)
        if state.failure == "head_unreadable":
            return None
        if state.failure == "head_changed" and len(state.heads) == 2:
            return "different"
        return "original HEAD"

    async def judge(spec_dir, project_dir, prompt, verbose):
        assert json.loads((spec / "status.json").read_text())["status"] == "evaluating"
        call = len(state.calls)
        state.calls.append(prompt)
        verdicts.unlink(missing_ok=True)
        if call >= state.votes:
            assert "## REPLACEMENTS" in prompt
            if "Judge each spec_contradiction replacement" in prompt:
                assert "Judge each spec_contradiction replacement" in prompt
            else:
                assert "at least as strongly" in prompt
            if state.failure == "second_raise":
                raise RuntimeError("second vote failed after unlink")
            if state.failure == "cancel":
                raise asyncio.CancelledError
            if call - state.votes < state.crashed_second:
                verdicts.write_text('{"verdicts": []}')
                return None, "evaluator_session_error", "crashed"
            if state.failure == "file_removed_during_vote":
                missing_id = "original" if state.ids[0] == "original" else "b"
                (spec / f"tests/test_{missing_id}_regen1.py").unlink(missing_ok=True)
            rows = [
                _row(
                    test_id,
                    state.second_verdict,
                    state.second_quotes[call - state.votes],
                )
                for test_id in state.replacement_bundles
                if not (state.failure == "omitted_vote" and test_id == "b-regen1")
            ]
            if not state.second_judged:
                for row in rows:
                    row["judged"] = False
        else:
            if call == state.crashed_first:
                return None, "evaluator_session_error", "crashed"
            rows = [
                _row(
                    tid,
                    "accept"
                    if tid in state.accepted
                    else "flag"
                    if tid in state.flagged
                    else state.verdict,
                    state.quotes[call],
                )
                for tid in state.ids
            ]
        doc = {"verdicts": rows}
        verdicts.write_text(json.dumps(doc))
        return doc, "", ""

    async def generate(spec_dir, subtask, brief, *, project_dir, verbose):
        test_id = subtask["id"]
        state.attempts.append(test_id)
        status = json.loads((spec / "status.json").read_text())
        assert status["status"] == "evaluating"
        assert status["phase"].startswith("evaluator_regenerating_")
        assert "assert original_source" in brief
        assert AC in brief
        assert "Never weaken" in brief
        if state.quotes[0] and state.stability == StabilityVerdict.CONSISTENT_FAIL:
            assert f"Quoted AC: {state.quotes[0]}" in brief
        if state.failure == "generate_raise":
            raise RuntimeError("generator failed")
        if state.failure == "no_replacement" or (
            state.failure == "one_missing" and test_id == "b"
        ):
            return None
        test_file = gen_functional._regenerated_test_path(
            Path(subtask["files_to_create"][0])
        ).as_posix()
        assert not (spec / test_file).exists()
        if state.failure != "missing_file":
            (spec / test_file).write_text("# replacement")
        if state.failure == "sibling_generate_raise" and test_id == "b":
            raise RuntimeError("sibling generator failed after writing its file")
        replacement_id = test_id + "-regen1"
        return gen_functional.GeneratedTest(
            replacement_id,
            test_file,
            dict(subtask, id=replacement_id, files_to_create=[test_file]),
        )

    def build(spec_dir, project_dir, *lanes, staged_tests=None, browser_findings=None):
        assert spec_dir == spec and project_dir == project
        subtasks = [subtask for lane in lanes for subtask in lane]
        assert subtasks
        assert all(st["id"].endswith("-regen1") for st in subtasks)
        state.built.extend(st["id"] for st in subtasks)
        if state.checkout_edit is not None:
            state.checkout_edit.write_text("# changed during regeneration")
        if state.stage_replacement:
            for st in subtasks:
                evaluator._stage_browser_test(spec_dir, project_dir, st, staged_tests)
        if state.failure == "build_raise":
            raise RuntimeError("signal runner failed")
        if state.failure == "no_bundles":
            return []
        bundles = [
            _bundle(
                st["id"],
                spec / st["files_to_create"][0],
                state.second_stability,
                state.second_mutation,
                failure_kind=state.second_failure_kind,
            )
            for st in subtasks
            if not (state.failure == "missing_bundle" and st["id"] == "b-regen1")
        ]
        state.replacement_bundles = [bundle.test_id for bundle in bundles]
        return bundles

    async def run():
        monkeypatch.setenv("TFACTORY_VERDICT_VOTES", str(state.votes))
        (spec / "status.json").write_text(json.dumps({"status": "evaluating"}))
        subtasks = [
            {
                "id": tid,
                "status": "completed",
                "lane": state.lane,
                "rationale": AC,
                "files_to_create": [_row(tid)["test_file"]],
            }
            for tid in state.ids
        ]
        phases = [{"name": f"AC#1: {AC}", "subtasks": subtasks}]
        if state.phase_split:
            phases = [
                {"name": f"AC#1: {AC}", "subtasks": subtasks[:1]},
                {"name": f"AC#2: {OTHER_AC}", "subtasks": subtasks[1:]},
            ]
        plan = {"phases": phases}
        if state.extra_ac:
            plan["final_acceptance"] = [state.extra_ac]
        (spec / "test_plan.json").write_text(json.dumps(plan))
        bundles = []
        for st in subtasks:
            path = spec / st["files_to_create"][0]
            path.write_text("assert original_source")
            bundles.append(
                _bundle(
                    st["id"],
                    path,
                    # an accepted test is one whose runs passed (Factory#3985)
                    StabilityVerdict.STABLE
                    if st["id"] in state.accepted
                    else state.stability,
                    MutationVerdict.KILLED,
                    failure_kind="assertion" if state.assertion_failure else None,
                )
            )
        assert await evaluator._run_evaluator_session(spec, project, bundles, False)
        status = json.loads((spec / "status.json").read_text())
        assert status["status"] == "evaluated"
        assert status["tests_evaluated"] == status["verdicts_count"] == len(state.ids)
        return json.loads(verdicts.read_bytes())

    monkeypatch.setattr(evaluator, "_apply_lane_attribution", capture_first)
    monkeypatch.setattr(evaluator, "_git_head", git_head)
    monkeypatch.setattr(evaluator, "_judge_once", judge)
    monkeypatch.setattr(evaluator, "_build_all_bundles", build)
    monkeypatch.setattr(
        evaluator, "_maybe_run_build", lambda *_: pytest.fail("rebuilt the product")
    )
    monkeypatch.setattr(gen_functional, "regenerate_test", generate)
    monkeypatch.setattr(confidence, "enrich_verdicts", enrich)
    state.run = run
    return state


def _contradiction_scenario(state):
    state.ids = ["original", "passing"]
    state.accepted = ["passing"]
    state.stability = StabilityVerdict.CONSISTENT_FAIL
    state.assertion_failure = True
    state.quotes = [AC] * 3
    state.second_verdict = "reject"
    state.second_quotes = [AC] * 3
    state.second_stability = StabilityVerdict.CONSISTENT_FAIL
    state.second_failure_kind = "assertion"


@pytest.mark.asyncio
async def test_confirmed_contradiction_discards_and_cleans_replacement(scenario):
    _contradiction_scenario(scenario)
    result = await scenario.run()
    assert [row["test_id"] for row in result["verdicts"]] == ["passing"]
    [entry] = result["regenerated"]
    assert entry["outcome"] == "discarded"
    assert entry["replacement_quote"] == AC
    assert (
        entry["reason"]
        == "original and replacement both contradict the quoted criterion"
    )
    assert not (scenario.spec / "tests/test_original_regen1.py").exists()


@pytest.mark.asyncio
async def test_discard_exception_restores_first_pass_bytes(scenario, monkeypatch):
    _contradiction_scenario(scenario)
    monkeypatch.setattr(
        regeneration, "check_merge_invariant", lambda *_: "injected failure"
    )
    await scenario.run()
    assert scenario.verdicts.read_bytes() == scenario.first
    assert not (scenario.spec / "tests/test_original_regen1.py").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "two_votes",
        "missing_second_vote",
        "missing_quote",
        "unjudged_second_vote",
        "different_ac",
        "wrong_stability",
        "wrong_failure_kind",
        "missing_file",
        "no_phase_pass",
        "no_run_accept",
        "test_quality",
        "no_replacement",
    ],
)
async def test_discard_gate_keeps_reject_when_evidence_is_incomplete(scenario, failure):
    _contradiction_scenario(scenario)
    if failure == "two_votes":
        scenario.votes = 2
        scenario.quotes = [AC] * 2
    elif failure == "missing_second_vote":
        scenario.crashed_second = 1
    elif failure == "missing_quote":
        scenario.second_quotes[1] = None
    elif failure == "unjudged_second_vote":
        scenario.second_judged = False
    elif failure == "different_ac":
        scenario.second_quotes = [OTHER_AC] * 3
        scenario.extra_ac = OTHER_AC
    elif failure == "wrong_stability":
        scenario.second_stability = StabilityVerdict.STABLE
    elif failure == "wrong_failure_kind":
        scenario.second_failure_kind = "import"
    elif failure == "missing_file":
        scenario.failure = "file_removed_during_vote"
    elif failure == "no_phase_pass":
        scenario.phase_split = True
    elif failure == "no_run_accept":
        scenario.accepted = []
        scenario.flagged = ["passing"]
    elif failure == "test_quality":
        scenario.stability = StabilityVerdict.STABLE
    elif failure == "no_replacement":
        scenario.failure = "no_replacement"
    result = await scenario.run()
    assert any(
        row["test_id"] == "original" and row["verdict"] == "reject"
        for row in result["verdicts"]
    )
    [entry] = result["regenerated"]
    assert entry["outcome"] == "kept_reject"


@pytest.mark.asyncio
async def test_corrected_replacement_is_replaced(scenario):
    _contradiction_scenario(scenario)
    scenario.second_verdict = "accept"
    scenario.second_stability = StabilityVerdict.STABLE
    result = await scenario.run()
    assert any(
        row["test_id"] == "original-regen1" and row["verdict"] == "accept"
        for row in result["verdicts"]
    )
    assert result["regenerated"][0]["outcome"] == "replaced"


@pytest.mark.parametrize("note", ["", "  \n ", 42, "a" * 600])
def test_contradiction_brief_note_rules(tmp_path, note):
    source = tmp_path / "tests/test_original.py"
    source.parent.mkdir()
    source.write_text("assert original_source")
    row = _row("original", quote=AC)
    row["semantic_notes"] = note
    subtask = {"files_to_create": ["tests/test_original.py"], "rationale": AC}
    candidate = regeneration.Candidate("original", "spec_contradiction", AC, AC)
    _, brief = evaluator._prepare_replacement(tmp_path, subtask, candidate, row)
    assert "correct or drop that expectation and keep the rest" in brief
    if isinstance(note, str) and note.strip():
        assert f"Judge's note: {note[:500]}" in brief
        assert "a" * 501 not in brief
    else:
        assert "Judge's note:" not in brief


def test_contradiction_brief_collapses_note_and_quality_is_unchanged(tmp_path):
    source = tmp_path / "tests/test_original.py"
    source.parent.mkdir()
    source.write_text("assert original_source")
    row = _row("original")
    row["semantic_notes"] = "  first\n second  "
    subtask = {"files_to_create": ["tests/test_original.py"], "rationale": AC}
    candidate = regeneration.Candidate("original", "spec_contradiction", AC, AC)
    _, brief = evaluator._prepare_replacement(tmp_path, subtask, candidate, row)
    assert "Judge's note: first second\n" in brief
    _, quality = evaluator._prepare_replacement(
        tmp_path, subtask, regeneration.Candidate("original", "test_quality"), row
    )
    assert quality == (
        "Regenerate original. Reason kind: test_quality\n"
        f"Rejection reasons: {json.dumps(row['reasons'])}\n"
        f"Acceptance criterion: {AC}\n"
        "Assert the acceptance criterion's behaviour fully, including ordering "
        "and edge cases targeted by the original. Never weaken an expectation "
        "to make the test pass.\n\n"
        "Original test source:\nassert original_source"
    )


def test_replacement_prompt_keeps_quality_bytes_and_isolates_contradiction(tmp_path):
    from prompts_pkg.prompts import get_tfactory_evaluator_prompt

    original = _row("original")
    quality = {
        "original": original,
        "replacement_id": "original-regen1",
        "reason_kind": "test_quality",
    }
    base = get_tfactory_evaluator_prompt(tmp_path, tmp_path, [])
    expected = (
        base + "\n\n## REPLACEMENTS\n"
        "Each listed test replaces a previously rejected test. A replacement "
        "must assert the originally targeted behaviour at least as strongly "
        "as the original. Accept only then, otherwise reject.\n"
        + json.dumps(
            [
                {
                    "replacement_id": "original-regen1",
                    "original_id": "original",
                    "original_test_file": original["test_file"],
                    "rejection_reasons": original["reasons"],
                }
            ],
            indent=2,
        )
    )
    assert evaluator._replacement_prompt(tmp_path, tmp_path, [], [quality]) == expected
    contradiction = dict(quality, reason_kind="spec_contradiction", quoted_ac=AC)
    prompt = evaluator._replacement_prompt(tmp_path, tmp_path, [], [contradiction])
    context = json.loads(
        prompt.split("Judge each spec_contradiction replacement", 1)[1].split("\n", 1)[
            1
        ]
    )
    assert context == [
        {
            "replacement_id": "original-regen1",
            "original_id": "original",
            "original_test_file": original["test_file"],
            "reason_kind": "spec_contradiction",
        }
    ]
    assert "rejection_reasons" not in prompt.split("## REPLACEMENTS", 1)[1]
    assert "quoted_ac" not in prompt.split("## REPLACEMENTS", 1)[1]
    mixed = evaluator._replacement_prompt(
        tmp_path, tmp_path, [], [quality, contradiction]
    )
    assert "Each test_quality replacement replaces" in mixed
    assert "A test_quality replacement must assert" in mixed
    assert "Each listed test replaces" not in mixed.split("## REPLACEMENTS", 1)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("tracked", [True, False])
@pytest.mark.parametrize("already_dirty", [True, False])
async def test_product_checkout_change_keeps_all_originals(
    scenario: SimpleNamespace, tracked: bool, already_dirty: bool
) -> None:
    scenario.ids = ["a", "b"]
    product_file = scenario.project / ("product.py" if tracked else "untracked.txt")
    if already_dirty:
        product_file.write_text("# dirty before regeneration")
    scenario.checkout_edit = product_file

    result = await scenario.run()

    first_rows = json.loads(scenario.first)["verdicts"]
    assert result["verdicts"] == first_rows
    outcomes = [(e["outcome"], e["reason"]) for e in result["regenerated"]]
    assert outcomes == [("kept_reject", "checkout_changed")] * len(scenario.ids)
    violation = regeneration.check_merge_invariant(
        first_rows, result["verdicts"], result["regenerated"]
    )
    assert violation is None
    assert len(scenario.calls) == scenario.votes
    assert product_file.read_text() == "# changed during regeneration"
    assert not list(scenario.spec.rglob("*_regen1*"))


@pytest.mark.asyncio
async def test_tfactory_state_inside_checkout_is_not_a_product_change(
    scenario: SimpleNamespace,
) -> None:
    # The spec workspace normally lives in <project>/.tfactory, untracked and not ignored.
    scenario.lane = "browser"
    scenario.stage_replacement = True
    state_file = scenario.project / ".tfactory" / "specs" / "001" / "status.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text("{}")
    scenario.checkout_edit = state_file

    result = await scenario.run()

    [entry] = result["regenerated"]
    assert entry["outcome"] == "replaced"
    assert entry["reason"] != "checkout_changed"


@pytest.mark.asyncio
async def test_staged_replacement_allows_second_vote(scenario: SimpleNamespace) -> None:
    scenario.lane = "browser"
    scenario.stage_replacement = True

    result = await scenario.run()

    [row] = result["verdicts"]
    [entry] = result["regenerated"]
    assert entry["outcome"] == "replaced"
    assert entry["reason"] != "checkout_changed"
    assert row["test_id"] == "original-regen1"
    assert (scenario.project / row["test_file"]).read_text() == "# replacement"
    assert len(scenario.calls) == 2 * scenario.votes


@pytest.mark.asyncio
@pytest.mark.parametrize("votes", [1, 3])
async def test_replaces_once_and_archives_raw_votes(scenario, votes):
    scenario.votes = votes
    replacement_path = scenario.spec / "tests/test_original_regen1.py"
    replacement_path.write_text("stale replacement")
    (scenario.findings / "verdicts.pass1.vote0.json").write_text("stale archive")
    result = await scenario.run()
    [row] = result["verdicts"]
    assert row["test_id"] == "original-regen1"
    assert row["test_file"] == "tests/test_original_regen1.py"
    assert row["lane"] == "unit"
    assert row["regenerated_from"] == "original"
    assert row["verdict"] == "accept"
    assert replacement_path.read_text() == "# replacement"
    [entry] = result["regenerated"]
    assert entry["original"] == json.loads(scenario.first)["verdicts"][0]
    assert entry["outcome"] == "replaced"
    assert entry["replacement_id"] == row["test_id"]
    assert entry["reason_kind"] == "test_quality"
    assert "quoted_ac" not in entry
    assert scenario.attempts == ["original"]
    assert scenario.built == ["original-regen1"]
    assert len(scenario.calls) == 2 * votes
    for i in range(votes):
        archive = scenario.findings / f"verdicts.pass1.vote{i}.json"
        if votes > 1:
            assert json.loads(archive.read_text()) == {"verdicts": [_row("original")]}
        else:
            assert not archive.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "stability", "mutation", "lane", "expected"),
    [
        ("reject", "stable", "killed", "unit", "reject"),
        ("accept", "flaky", "killed", "unit", "reject"),
        ("accept", "stable", "survived", "unit", "reject"),
        ("accept", "stable", "not_run", "unit", "reject"),
        ("accept", "stable", "not_run", "api", "flag"),
        ("accept", "stable", "no_mutation", "api", "reject"),
    ],
)
async def test_applies_replacement_gate(
    scenario, verdict, stability, mutation, lane, expected
):
    scenario.second_verdict = verdict
    scenario.second_stability = StabilityVerdict(stability)
    scenario.second_mutation = MutationVerdict(mutation)
    scenario.lane = lane
    result = await scenario.run()
    [row] = result["verdicts"]
    [entry] = result["regenerated"]
    assert row["verdict"] == expected
    if expected == "reject":
        assert row == entry["original"] == json.loads(scenario.first)["verdicts"][0]
        assert entry["outcome"] == "kept_reject"
        assert not (scenario.spec / "tests/test_original_regen1.py").exists()
    else:
        assert entry["outcome"] == "replaced"
        assert row["lane"] == "api"
        assert any("capped at flag" in reason for reason in row["reasons"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason", "attempts"),
    [
        ("no_replacement", "no replacement generated", ["original"]),
        ("head_unreadable", "git HEAD unreadable", []),
    ],
)
async def test_no_second_vote_without_generation(scenario, failure, reason, attempts):
    scenario.failure = failure
    result = await scenario.run()
    assert result["verdicts"] == json.loads(scenario.first)["verdicts"]
    [entry] = result["regenerated"]
    assert entry["outcome"] == "kept_reject"
    assert entry["reason"] == reason
    assert entry["replacement_id"] is None
    assert len(scenario.calls) == scenario.votes
    assert scenario.attempts == attempts
    assert scenario.built == []
    assert not list(scenario.findings.glob("verdicts.pass1.vote*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason", "replacement_id"),
    [
        ("one_missing", "no replacement generated", None),
        ("missing_bundle", "replacement bundle missing", "b-regen1"),
        ("omitted_vote", "replacement verdict missing", "b-regen1"),
        ("file_removed_during_vote", "a selected replacement is missing", "b-regen1"),
    ],
)
async def test_incomplete_replacement_keeps_only_its_original(
    scenario, failure, reason, replacement_id
):
    scenario.ids = ["a", "b"]
    scenario.failure = failure
    result = await scenario.run()
    kept, replacement = result["verdicts"]
    assert kept == json.loads(scenario.first)["verdicts"][1]
    assert kept["test_id"] == "b"
    assert kept["verdict"] == "reject"
    assert replacement["test_id"] == "a-regen1"
    assert replacement["verdict"] == "accept"
    replaced_entry, kept_entry = result["regenerated"]
    assert replaced_entry["outcome"] == "replaced"
    assert kept_entry["original"] == kept
    assert kept_entry["outcome"] == "kept_reject"
    assert kept_entry["reason"] == reason
    assert kept_entry["replacement_id"] == replacement_id
    assert (scenario.spec / "tests/test_a_regen1.py").is_file()
    assert not (scenario.spec / "tests/test_b_regen1.py").exists()
    assert len(scenario.calls) == 2 * scenario.votes
    if failure == "missing_bundle":
        assert '"replacement_id": "b-regen1"' not in scenario.calls[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("crashed", "test_id", "verdict", "outcome"),
    [
        (1, "original-regen1", "accept", "replaced"),
        (2, "original", "reject", "kept_reject"),
        (3, "original", "reject", "kept_reject"),
    ],
)
async def test_replacement_vote_counts_crashes_as_rejects(
    scenario, crashed, test_id, verdict, outcome
):
    scenario.crashed_second = crashed
    result = await scenario.run()
    [row] = result["verdicts"]
    [entry] = result["regenerated"]
    assert row["test_id"] == test_id
    assert row["verdict"] == verdict
    assert entry["outcome"] == outcome
    assert (scenario.spec / "tests/test_original_regen1.py").exists() == (
        outcome == "replaced"
    )
    assert len(scenario.calls) == 2 * scenario.votes
    if crashed == scenario.votes:
        assert entry["reason"] == "replacement vote failed"
    elif outcome == "kept_reject":
        assert entry["reason"] == "replacement was not judged accept or flag"


@pytest.mark.asyncio
async def test_no_replacement_bundles_keeps_raw_first_pass_votes(scenario):
    scenario.failure = "no_bundles"
    result = await scenario.run()
    assert result["verdicts"] == json.loads(scenario.first)["verdicts"]
    [entry] = result["regenerated"]
    assert entry["outcome"] == "kept_reject"
    assert entry["reason"] == "replacement bundle missing"
    assert len(scenario.calls) == scenario.votes
    for i in range(scenario.votes):
        vote = scenario.findings / f"verdicts.vote{i}.json"
        assert json.loads(vote.read_text()) == {"verdicts": [_row("original")]}
    assert not list(scenario.findings.glob("verdicts.pass1.vote*.json"))
    assert not list(scenario.spec.rglob("*_regen1*"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "generate_raise",
        "sibling_generate_raise",
        "missing_file",
        "build_raise",
        "second_raise",
        "enrich",
        "invariant",
        "head_changed",
    ],
)
async def test_pass_failure_restores_first_pass_bytes(scenario, monkeypatch, failure):
    scenario.failure = failure
    if failure == "sibling_generate_raise":
        scenario.ids = ["a", "b"]
    if failure == "invariant":
        monkeypatch.setattr(
            regeneration, "check_merge_invariant", lambda *_: "violation"
        )
    await scenario.run()
    assert scenario.verdicts.read_bytes() == scenario.first
    assert not list(scenario.spec.rglob("*_regen1*"))
    if failure in ("second_raise", "enrich", "invariant"):
        assert len(scenario.calls) > scenario.votes
    if failure == "head_changed":
        assert len(scenario.heads) == 2
        assert len(scenario.calls) == scenario.votes


@pytest.mark.asyncio
async def test_cancellation_restores_first_pass_bytes(scenario):
    scenario.failure = "cancel"
    with pytest.raises(asyncio.CancelledError):
        await scenario.run()
    assert len(scenario.calls) > scenario.votes
    assert scenario.verdicts.read_bytes() == scenario.first
    assert not list(scenario.spec.rglob("*_regen1*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("quoting", ["split", "stale", "unanimous"])
async def test_product_failure_requires_current_unanimous_quoted_contradiction(
    scenario, quoting
):
    scenario.stability = StabilityVerdict.CONSISTENT_FAIL
    scenario.assertion_failure = True
    scenario.quotes = [AC, AC, None if quoting == "split" else AC]
    if quoting == "stale":
        scenario.crashed_first = 2
        stale = scenario.findings / "verdicts.vote2.json"
        stale.write_text(json.dumps({"verdicts": [_row("original", quote=AC)]}))
    scenario.second_verdict = "reject"
    result = await scenario.run()
    assert result["verdicts"] == json.loads(scenario.first)["verdicts"]
    assert result["verdicts"][0]["verdict"] == "reject"
    if quoting == "unanimous":
        assert scenario.attempts == ["original"]
        [entry] = result["regenerated"]
        assert entry["quoted_ac"] == AC
        assert entry["reason_kind"] == "spec_contradiction"
        assert entry["outcome"] == "kept_reject"
        assert AC in scenario.calls[-1]
    else:
        assert not scenario.attempts
        assert "regenerated" not in result


@pytest.mark.asyncio
async def test_generation_cap_and_stable_order(scenario):
    scenario.ids = ["e", "b", "d", "a", "c"]
    result = await scenario.run()
    assert scenario.attempts == ["a", "b", "c"]
    assert [e["original"]["test_id"] for e in result["regenerated"]] == list("abcde")
    for entry in result["regenerated"][3:]:
        assert entry["outcome"] == "kept_reject"
        assert entry["replacement_id"] is None
        assert entry["reason"] == "over the per-run regeneration cap (3)"
    assert [
        row["test_id"] for row in result["verdicts"] if row["verdict"] == "reject"
    ] == [
        "e",
        "d",
    ]


@pytest.mark.asyncio
async def test_no_rejects_leaves_first_pass_alone(scenario):
    scenario.verdict = "accept"
    result = await scenario.run()
    assert "regenerated" not in result
    assert not scenario.attempts
    assert not scenario.heads
    assert scenario.verdicts.read_bytes() == scenario.first
    assert len(list(scenario.findings.glob("verdicts.vote*.json"))) == scenario.votes
    assert not list(scenario.findings.glob("verdicts.pass1.vote*.json"))


@pytest.mark.asyncio
async def test_preserves_non_candidates_during_successful_merge(scenario):
    scenario.ids = ["original", "already-accepted"]
    scenario.accepted = ["already-accepted"]
    result = await scenario.run()
    assert scenario.attempts == ["original"]
    untouched = json.loads(scenario.first)["verdicts"][1]
    assert result["verdicts"][0] == untouched
    assert result["verdicts"][1]["regenerated_from"] == "original"


@pytest.mark.parametrize(
    ("row", "stability", "mutation", "lane", "expected"),
    [
        (None, "stable", "killed", "unit", (False, False)),
        (
            {"verdict": "accept", "judged": False},
            "stable",
            "killed",
            "unit",
            (False, False),
        ),
        ({"verdict": "reject"}, "stable", "killed", "unit", (False, False)),
        ({"verdict": "flag"}, "stable", "killed", "unit", (True, False)),
        ({"verdict": "accept"}, None, "killed", "unit", (False, False)),
        ({"verdict": "accept"}, "flaky", "killed", "unit", (False, False)),
        ({"verdict": "accept"}, "stable", "survived", "api", (False, False)),
        ({"verdict": "accept"}, "stable", "error", "api", (False, False)),
        ({"verdict": "accept"}, "stable", "unknown", "api", (False, False)),
        ({"verdict": "accept"}, "stable", "no_mutation", "api", (False, False)),
        ({"verdict": "accept"}, "stable", None, "api", (True, True)),
        ({"verdict": "flag"}, "stable", "not_run", "browser", (True, True)),
        ({"verdict": "accept"}, "stable", None, "functional", (False, False)),
        ({"verdict": "accept"}, "stable", "not_run", "", (False, False)),
        ({"verdict": "accept"}, "stable", "not_run", None, (False, False)),
        ({"verdict": "accept"}, "stable", "not_run", "unknown", (False, False)),
        ({"verdict": "accept"}, "stable", "killed", "unknown", (True, False)),
    ],
)
def test_replacement_gate(row, stability, mutation, lane, expected):
    bundle = _bundle("x", Path("unused"), stability, mutation)
    counts, cap, reason = regeneration.replacement_gate(row, bundle, lane)
    assert (counts, cap) == expected
    assert reason


@pytest.mark.parametrize(
    ("stability", "lane", "counts"),
    [
        ("stable", "unit", True),
        ("stable", "functional", True),
        ("stable", None, False),
        ("flaky", "unit", False),
        ("consistent_fail", "unit", False),
    ],
)
def test_a_language_without_a_mutation_step_needs_no_mutation(stability, lane, counts):
    bundle = _bundle("x", Path("unused"), stability, None, mutation_step=False)
    got = regeneration.replacement_gate({"verdict": "accept"}, bundle, lane)
    assert got[:2] == (counts, False)


def _in_git(root: Path, *args: str) -> None:
    who = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    off = ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(root), *who, *off, *args], check=True)


def _checkout_with(root: Path, *tracked: str) -> Path:
    _in_git(root, "init", "-q", "--template=")
    for name in ("product.go", *tracked):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text("first")
    _in_git(root, "add", ".")
    _in_git(root, "commit", "-qm", "fixture")
    return root


@pytest.mark.parametrize("name", ["junit.xml", "cover.out", "coverage.xml"])
def test_the_go_lanes_own_reports_are_not_a_product_change(tmp_path, name):
    root = _checkout_with(tmp_path)
    before = evaluator._checkout_snapshot(root)
    (root / ".tf_gotest").mkdir()
    (root / ".tf_gotest" / name).write_text("times")
    assert evaluator._checkout_snapshot(root) == before == []


@pytest.mark.parametrize(
    ("name", "tracked"),
    [
        (".tf_gotest/junit.xml", True),
        (".tf_gotest/config", False),
        (".tf_other/junit.xml", False),
        ("sub/.tf_gotest/junit.xml", False),
        ("product.go", True),
    ],
)
def test_every_other_file_is_a_product_change(tmp_path, name, tracked):
    root = _checkout_with(tmp_path, *([name] if tracked else []))
    before = evaluator._checkout_snapshot(root)
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text("changed")
    assert evaluator._checkout_snapshot(root) != before


def test_replacement_gate_requires_bundle():
    assert regeneration.replacement_gate({"verdict": "accept"}, None, "unit")[:2] == (
        False,
        False,
    )


def test_merge_invariant():
    original = _row("a")
    other = _row("b", "accept")
    replacement = _row("a-regen1", "flag")
    entry = {"original": original, "replacement_id": "a-regen1", "outcome": "replaced"}
    check = regeneration.check_merge_invariant
    assert check([original, other], [other, replacement], [entry]) is None
    assert check([original, other], [original, other], []) is None
    assert check([original, other], [other], [])
    assert check([original, other], [original, dict(other, reasons=[])], [])
    assert check([original, other], [dict(original, verdict="flag"), other], [])
    assert check([original, other], [original, other, replacement], [])
    assert check([original, other], [other], [entry])
    assert check(
        [original, other], [other, dict(replacement, verdict="reject")], [entry]
    )
    assert check([original, other], [other, replacement], [entry] * 4)
    assert check([original, other], [other, replacement, replacement], [entry])
    assert check([original, other], [other, replacement, original], [entry])


def test_plan_row_resolves_a_replacement_through_its_original() -> None:
    from agents.evaluator import _plan_row, _resolve_subtask

    subtask = {"id": "orig", "files_to_create": ["tests/test_orig.py"]}
    plan = {"phases": [{"name": "AC#1: x", "subtasks": [subtask]}]}
    replacement = {
        "test_id": "orig-regen1",
        "test_file": "tests/test_orig_regen1.py",
        "regenerated_from": "orig",
    }
    assert _resolve_subtask(plan, replacement) is None
    assert _resolve_subtask(plan, _plan_row(replacement)) is subtask
    plain = {"test_id": "orig", "test_file": "tests/test_orig.py"}
    assert _plan_row(plain) is plain


def test_rewritten_browser_test_runs_again_in_the_browser_lane(tmp_path, monkeypatch):
    """#2054: with the app started; only the rewrite; the first run's files stay."""
    from agents import nix_env

    findings = tmp_path / "findings"
    (findings / "screenshots").mkdir(parents=True)
    first = {
        findings / "browser_evidence.json": json.dumps({"a.spec.js": False}),
        findings / "screenshots" / "junit.xml": "<first-pass/>",
        findings / "screenshots" / "a__test-failed-1.png": "first picture",
    }
    for path, text in first.items():
        path.write_text(text)
    ran = []

    def lane(spec_dir, project_dir, *, rerun):
        findings_dir, only = rerun
        ran.append(only)
        assert {p: p.read_text() for p in first} == first  # a kill loses nothing
        findings_dir.mkdir(parents=True, exist_ok=True)
        (findings_dir / "browser_evidence.json").write_text(
            json.dumps({"a_regen1.spec.js": True})
        )

    monkeypatch.setattr(nix_env, "run_browser_evidence", lane)
    subtask = {
        "id": "a-regen1",
        "lane": "browser",
        "status": "completed",
        "files_to_create": ["tests/a_regen1.spec.js"],
    }
    [bundle] = evaluator._rerun_browser_lane(tmp_path, tmp_path, [subtask], set())

    assert ran == [{tmp_path / "tests/a_regen1.spec.js"}]
    assert bundle.stability.verdict == StabilityVerdict.STABLE
    assert {p: p.read_text() for p in first} == first


@pytest.mark.parametrize(
    "rewrite,verdict,outcome",
    [
        ("def test_a():\n    assert 1 == 2\n", "accept", "replaced"),
        ("def test_a():\n    assert True\n", "accept", "kept_reject"),  # check lost
        ("def test_a():\n    assert 1 == 2\n", "flag", "kept_reject"),
        ("def test_a():\n    assert 1 == 2\n", "reject", "kept_reject"),  # app is wrong
    ],
)
def test_faulty_test_rewrite_gate(tmp_path, rewrite, verdict, outcome):
    original = _row("a")
    (tmp_path / "a_regen1.py").write_text(rewrite)
    gen = gen_functional.GeneratedTest("a-regen1", "a_regen1.py", {})
    entry = {
        "original": original,
        "reason_kind": regeneration.REASON_TEST_FAULT,
        "replacement_id": "a-regen1",
        "outcome": "kept_reject",
    }
    rows = [original]
    bundle = _bundle(
        "a-regen1",
        tmp_path / "a_regen1.py",
        StabilityVerdict.STABLE,
        MutationVerdict.KILLED,
    )

    evaluator._merge_replacement_rows(
        tmp_path,
        rows,
        [(gen, entry, "unit")],
        [bundle],
        {"verdicts": [_row("a-regen1", verdict)]},
        sources={"a": "def test_a():\n    assert 1 == 2\n"},
        docs2=[
            {
                "verdicts": [
                    dict(_row("a-regen1"), verdict="accept", rewrite_keeps_checks=True)
                ]
            }
        ]
        * 3,
    )

    assert entry["outcome"] == outcome
    assert (rows == [original]) == (outcome == "kept_reject")
    assert regeneration.check_merge_invariant([original], rows, [entry]) is None


GO_TEST = """package a

func TestSum(t *testing.T) {
	in := 1
	if got := Sum(in, 2); got != 3 {
		t.Errorf("Sum = %d", got)
	}
}
"""


@pytest.mark.parametrize(
    ("change", "keeps", "outcome"),
    [
        (("in := 1", "in := 0 + 1"), True, "replaced"),
        (("in := 1", "in := 0 + 1"), False, "kept_reject"),
        (("got != 3", "got < 3"), True, "kept_reject"),  # weaker, three yes votes
    ],
)
def test_a_faulty_go_test_can_be_replaced(tmp_path, change, keeps, outcome):
    original = _row("a")
    path = tmp_path / "a_regen1_test.go"
    # Staged beside the original: TFactory renamed the clash.
    path.write_text(GO_TEST.replace(*change).replace("TestSum", "TestTFGenSum"))
    entry = {
        "original": original,
        "reason_kind": regeneration.REASON_TEST_FAULT,
        "replacement_id": "a-regen1",
        "outcome": "kept_reject",
    }
    rows = [original]
    vote = dict(_row("a-regen1"), verdict="accept", rewrite_keeps_checks=keeps)
    evaluator._merge_replacement_rows(
        tmp_path,
        rows,
        [(gen_functional.GeneratedTest("a-regen1", path.name, {}), entry, "unit")],
        [_bundle("a-regen1", path, StabilityVerdict.STABLE, None, mutation_step=False)],
        {"verdicts": [_row("a-regen1", "accept")]},
        sources={"a": GO_TEST},
        docs2=[{"verdicts": [vote]}] * 3,
    )
    assert entry["outcome"] == outcome
    assert (rows == [original]) == (outcome == "kept_reject")


def test_test_setup_failure_is_rewritten_without_votes(scenario):
    scenario.stability = StabilityVerdict.CONSISTENT_FAIL
    original_run = scenario.run

    async def run():
        with pytest.MonkeyPatch.context() as patch:
            signals = evaluator.EvaluatorSignals

            def setup_failure(*args, **kwargs):
                if args[0] == "original":
                    kwargs["stability"].failure_kind = "test_setup"
                return signals(*args, **kwargs)

            patch.setattr(evaluator, "EvaluatorSignals", setup_failure)
            return await original_run()

    result = asyncio.run(run())

    [entry] = result["regenerated"]
    assert scenario.attempts == ["original"]
    assert entry["reason_kind"] == regeneration.REASON_TEST_FAULT
    # The stub's original holds no test: the rewrite cannot be compared to it.
    assert entry["outcome"] == "kept_reject"
    assert entry["reason"].startswith("no checks found")


@pytest.mark.parametrize(
    ("original", "rewrite"),
    [
        ("WidgetTest.java", "WidgetRegen1Test.java"),
        ("WidgetTests.java", "WidgetRegen1Tests.java"),
        ("WidgetTestCase.java", "WidgetRegen1TestCase.java"),
        ("WidgetIT.java", "WidgetRegen1IT.java"),
        ("TestWidget.java", "TestWidgetRegen1.java"),
        ("WidgetTest.kt", "WidgetRegen1Test.kt"),
        ("widget_test.py", "widget_test_regen1.py"),
        ("a_test.go", "a_regen1_test.go"),
    ],
)
def test_a_rewrite_has_a_name_the_build_finds(original, rewrite):
    got = gen_functional._regenerated_test_path(Path("src/test") / original)
    assert got == Path("src/test") / rewrite


def _renamed(tmp_path, suffix, source):
    path = tmp_path / f"WidgetRegen1Test.{suffix}"
    path.write_text(source)
    ok = gen_functional._rename_jvm_class(path, Path(f"src/WidgetTest.{suffix}"))
    return ok, path.read_text()


def test_a_java_rewrite_takes_its_files_class_name(tmp_path):
    source = (
        'class WidgetTest { String s = "WidgetTest"; Object c = WidgetTest.class; }'
    )
    assert _renamed(tmp_path, "java", source) == (
        True,
        'class WidgetRegen1Test { String s = "WidgetTest"; '
        "Object c = WidgetRegen1Test.class; }",
    )


@pytest.mark.parametrize("suffix", ["java", "kt"])
def test_only_code_takes_the_new_class_name(tmp_path, suffix):
    block = '"""\n  a "quoted" WidgetTest\n  """'
    source = f"class WidgetTest {{ val s = {block} /* WidgetTest */ }}"
    assert _renamed(tmp_path, suffix, source) == (
        True,
        f"class WidgetRegen1Test {{ val s = {block} /* WidgetTest */ }}",
    )


def test_a_class_name_in_backticks_is_renamed(tmp_path):
    source = "class `WidgetTest` { val c = WidgetTest::class }"
    assert _renamed(tmp_path, "kt", source) == (
        True,
        "class `WidgetRegen1Test` { val c = WidgetRegen1Test::class }",
    )


@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        # Java reads \u escapes anywhere: a lexer cannot say what is code.
        ("java", "class WidgetTest { // \\u000a int x; }"),
        ("kt", 'class WidgetTest { val s = "$WidgetTest" }'),
        ("kt", 'class WidgetTest { val s = "${ WidgetTest.X }" }'),
        # A member of something else that has the name.
        ("java", "class WidgetTest { boolean b = Flags.WidgetTest; }"),
        ("kt", "class WidgetTest { val b = flags?.WidgetTest }"),
        ("kt", "class WidgetTest { val b = flags.`WidgetTest` }"),
        # The file does not declare the class it names: whose is it?
        ("java", "class WidgetRegen1Test { int x = WidgetTest.X; }"),
        ("java", "class WidgetTest { /* open"),
    ],
)
def test_an_unsure_rename_is_refused(tmp_path, suffix, source):
    assert _renamed(tmp_path, suffix, source) == (False, source)


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["java", "kt"])
async def test_a_faulty_jvm_test_is_not_rewritten(tmp_path, monkeypatch, suffix):
    rel = f"src/test/WidgetTest.{suffix}"
    st = {"id": "a", "files_to_create": [rel]}
    (tmp_path / "test_plan.json").write_text(
        json.dumps({"phases": [{"subtasks": [st]}]})
    )
    monkeypatch.setattr(evaluator, "_git_head", lambda _: "head")
    monkeypatch.setattr(evaluator, "_checkout_snapshot", lambda *_: [])
    monkeypatch.setattr(
        gen_functional, "regenerate_test", lambda *_a, **_k: pytest.fail("rewritten")
    )
    row = _row("a")
    doc = {"verdicts": [row]}
    entries, generated, _, _ = await evaluator._collect_replacements(
        tmp_path,
        tmp_path,
        doc,
        [regeneration.Candidate("a", regeneration.REASON_TEST_FAULT)],
        False,
        {},
        {},
    )
    why = "TFactory cannot prove that a Java/Kotlin rewrite still checks the same thing"
    assert not generated
    assert (entries[0]["outcome"], entries[0]["reason"]) == ("kept_reject", why)
    assert row["verdict"] == "reject"
    assert regeneration.check_merge_invariant([row], [row], entries) is None


@pytest.mark.parametrize("stage", [".tf_maven", ".tf_gradle"])
def test_the_jvm_lanes_own_report_is_not_a_product_change(tmp_path, stage):
    root = _checkout_with(tmp_path)
    (root / stage).mkdir()
    (root / stage / "junit.xml").write_text("times")
    assert evaluator._checkout_snapshot(root) == []


@pytest.mark.parametrize(
    ("name", "tracked"),
    [
        (".tf_maven/junit.xml", True),
        (".tf_gradle/junit.xml", True),
        (".tf_maven/settings.xml", False),
        ("sub/.tf_gradle/junit.xml", False),
    ],
)
def test_other_files_beside_the_jvm_reports_are_a_change(tmp_path, name, tracked):
    root = _checkout_with(tmp_path, *([name] if tracked else []))
    before = evaluator._checkout_snapshot(root)
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text("changed")
    assert evaluator._checkout_snapshot(root) != before

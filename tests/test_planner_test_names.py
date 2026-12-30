"""The planner gives each Python test file its own name (#2041).

pytest stops at the second ``test_summary.py`` of a project whose test folders
are no packages, and none of the project's tests run.
"""

from types import SimpleNamespace

import pytest
from agents.planner import _normalise_same_test_names


def _names(project, *paths):
    subtasks = [SimpleNamespace(files_to_create=[p]) for p in paths]
    plan = SimpleNamespace(phases=[SimpleNamespace(subtasks=subtasks)])
    changed = _normalise_same_test_names(plan, project)
    return changed, [st.files_to_create[0] for st in subtasks]


def _write(project, *paths):
    for p in paths:
        (project / p).parent.mkdir(parents=True, exist_ok=True)
        (project / p).write_text("")


def test_the_second_file_of_a_name_is_renamed(tmp_path):
    assert _names(tmp_path, "tests/unit/test_a.py", "tests/api/test_a.py") == (
        True,
        ["tests/unit/test_a.py", "tests/api/test_api_a_tf.py"],
    )


def test_a_name_the_project_has_elsewhere_is_taken(tmp_path):
    _write(tmp_path, "tests/test_a.py", ".venv/lib/test_b.py", "node_modules/test_b.py")
    assert _names(tmp_path, "tests/api/test_a.py", "tests/api/test_b.py")[1] == [
        "tests/api/test_api_a_tf.py",
        "tests/api/test_b.py",
    ]


@pytest.mark.parametrize("path", ["tests/unit/test_a.py", "tests/api/test_api_a_tf.py"])
def test_a_test_planned_again_keeps_its_path(tmp_path, path):
    _write(tmp_path, "tests/unit/test_a.py", "tests/api/test_api_a_tf.py")
    assert _names(tmp_path, path) == (False, [path])
    assert _names(tmp_path, "tests/api/test_a.py")[1] == ["tests/api/test_api_a_tf.py"]


def test_two_folders_of_one_name_get_a_number(tmp_path):
    planned = ("a/api/test_x.py", "b/api/test_x.py", "c/api/test_x.py")
    assert _names(tmp_path, *planned)[1] == [
        "a/api/test_x.py",
        "b/api/test_api_x_tf.py",
        "c/api/test_api_x_tf2.py",
    ]


def test_other_languages_keep_their_names(tmp_path):
    paths = ["a/sum.test.js", "b/sum.test.js", "a/sum_test.go", "b/sum_test.go"]
    assert _names(tmp_path, *paths) == (False, paths)


def test_a_new_name_is_never_one_that_is_planned_or_written_by_the_project(tmp_path):
    _write(tmp_path, "tests/unit/test_a.py", "tests/api/test_api_a.py")
    planned = ("tests/api/test_a.py", "tests/api/test_api_a_tf.py")
    names = _names(tmp_path, *planned)[1]
    assert names == ["tests/api/test_api_a_tf2.py", "tests/api/test_api_a_tf.py"]

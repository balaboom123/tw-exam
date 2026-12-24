import json
import runpy
from pathlib import Path

import pytest

CHECKER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "check_project.py"))
SHARED = "def shared(value):\n    first = value + 1\n    second = first * 2\n    third = second - 3\n    return third\n"


def report(path, seconds=0.1):
    path.write_text(
        f'<testsuites><testsuite><testcase file="tests/test_a.py" line="4" name="test_a" time="{seconds}"/>'
        "</testsuite></testsuites>"
    )
    return path


@pytest.fixture
def project(tmp_path):
    """A small project whose baseline equals its present state."""
    for folder in ("app", "scripts", ".github/scripts"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "app/a.py").write_text(SHARED + "\n\nprint(shared(1))\n")
    junit = report(tmp_path / "tests.xml")
    arguments = ["--root", str(tmp_path), "--junit", str(junit)]
    assert CHECKER["main"]([*arguments, "--update"]) == 0
    assert CHECKER["main"](arguments) == 0
    return tmp_path, arguments


def branches(count):
    checks = "".join(f"    if value == {number}:\n        return {number}\n" for number in range(count))
    return f"def tangled(value):\n{checks}\n\nprint(tangled(1))\n"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (branches(21), "complexity of app/b.py::tangled: 22, allowed 20"),
        (SHARED + "\n\nprint(shared(2))\n", "duplicate lines: 5, was 0"),
        ("def forgotten():\n    return 1\n", "unused: app/b.py::forgotten"),
    ],
)
def test_a_worse_project_fails_and_names_the_place(project, capsys, source, message):
    root, arguments = project
    (root / "app/b.py").write_text(source)
    assert CHECKER["main"](arguments) == 1
    assert message in capsys.readouterr().out


def test_slower_tests_fail_and_faster_tests_pass(project, capsys):
    root, arguments = project
    report(root / "tests.xml", seconds=10)
    assert CHECKER["main"](arguments) == 1
    output = capsys.readouterr().out
    assert "10.0s tests/test_a.py:5 test_a" in output
    assert "slowest_test_cost" in output
    report(root / "tests.xml", seconds=0.01)
    assert CHECKER["main"](arguments) == 0


def test_the_committed_baseline_has_every_gate():
    baseline = json.loads((CHECKER["ROOT"] / CHECKER["BASELINE"]).read_text())
    assert CHECKER["regressions"](baseline, baseline) == []

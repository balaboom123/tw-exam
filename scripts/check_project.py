"""Report complex, duplicate, unused and slow code; fail when any is worse than the baseline.

Without --junit it runs the fast tests itself to time them. CI passes the report of its own run.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path("scripts/check_project_baseline.json")
SOURCES = ("app", "scripts", ".github/scripts")
MAX_COMPLEXITY = 20
MIN_DUPLICATE_LINES = 5
SLOW_TEST_SECONDS = 1.0
# Test times still vary between runs after the CPU-speed correction.
TIME_TOLERANCE = 2.0
FAST_TESTS = ("-q", "-m", "not repo_data", "-n", "4", "--dist", "worksteal")
# The standard library calls these methods by name.
OVERRIDES = set(dir(HTMLParser)) | set(dir(io.RawIOBase))
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def complexity(root: Path) -> dict[str, tuple[int, int]]:
    """Map path::function to its line and McCabe complexity."""
    folders = [folder for folder in SOURCES if (root / folder).is_dir()]
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--isolated", "--select", "C901", "--config",
         f"lint.mccabe.max-complexity={MAX_COMPLEXITY}", "--output-format", "json", *folders],
        cwd=root, capture_output=True, text=True, check=False,
    )
    if result.returncode not in {0, 1}:
        raise RuntimeError(result.stderr)
    found = {}
    for row in json.loads(result.stdout):
        path = Path(row["filename"]).resolve().relative_to(root.resolve()).as_posix()
        name, score = row["message"].split("`")[1], row["message"].split("(")[1].split(" ")[0]
        found[f"{path}::{name}"] = (row["location"]["row"], int(score))
    return found


def duplicates(trees: dict[str, ast.Module]) -> list[tuple[int, list[str]]]:
    """Group functions with the same arguments and body; give the lines a merge would save."""
    groups: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if not isinstance(node, FUNCTIONS):
                continue
            body = node.body[1:] if ast.get_docstring(node) else node.body
            size = (node.end_lineno or node.lineno) - node.lineno + 1
            if body and size >= MIN_DUPLICATE_LINES:
                key = ast.dump(node.args) + "".join(ast.dump(item) for item in body)
                groups[key].append((size, f"{path}:{node.lineno} {node.name}"))
    found = [
        (sum(size for size, _ in rows) - max(size for size, _ in rows), [name for _, name in rows])
        for rows in groups.values()
        if len(rows) > 1
    ]
    return sorted(found, reverse=True)


def _used_names(tree: ast.Module) -> Counter[str]:
    names: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names[node.id] += 1
        elif isinstance(node, ast.Attribute):
            names[node.attr] += 1
        elif isinstance(node, ast.alias):
            names[node.name] += 1
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names[node.value] += 1  # getattr hooks name their method in a string
    return names


def unused(trees: dict[str, ast.Module]) -> dict[str, int]:
    """Find functions, classes and methods that no non-test code names."""
    by_file = {path: _used_names(tree) for path, tree in trees.items()}
    everywhere = sum(by_file.values(), Counter[str]())
    imported = {
        alias.name
        for tree in trees.values()
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    found = {}
    for path, tree in trees.items():
        methods = [
            item for node in tree.body if isinstance(node, ast.ClassDef) for item in node.body
        ]
        for node in [*tree.body, *methods]:
            if not isinstance(node, (*FUNCTIONS, ast.ClassDef)):
                continue
            name = node.name
            if name in OVERRIDES or name.startswith("__"):
                continue
            # Equal private names in two files are different functions.
            private = name.startswith("_") and name not in imported
            if not (by_file[path] if private else everywhere)[name]:
                found[f"{path}::{name}"] = node.lineno
    return found


def cpu_seconds() -> float:
    """Time a fixed loop, so that test times compare between machines."""
    best = float("inf")
    for _ in range(5):
        start = time.perf_counter()
        sum(index * index % 7 for index in range(400_000))
        best = min(best, time.perf_counter() - start)
    return best


def slow_tests(report: Path) -> list[tuple[float, str]]:
    rows = []
    for case in ET.parse(report).getroot().iter("testcase"):
        place = f"{case.get('file')}:{int(case.get('line') or 0) + 1} {case.get('name')}"
        rows.append((float(case.get("time") or 0), place))
    if not rows:
        raise RuntimeError(f"No tests in {report}")
    return sorted(rows, reverse=True)


def measure(root: Path, report: Path) -> tuple[dict, list[str]]:
    """Return the numbers a baseline stores and the lines a person reads."""
    paths = [path for folder in SOURCES for path in sorted((root / folder).rglob("*.py"))]
    texts = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8") for path in paths}
    trees = {path: ast.parse(text) for path, text in texts.items()}
    scores, copies, dead = complexity(root), duplicates(trees), unused(trees)
    tests, unit = slow_tests(report), cpu_seconds()
    result = {
        "complexity": {key: score for key, (_line, score) in sorted(scores.items())},
        "duplicate_lines": sum(saved for saved, _ in copies),
        "unused": sorted(dead),
        "test_cost": round(sum(seconds for seconds, _ in tests) / unit),
        "slowest_test_cost": round(tests[0][0] / unit),
        "python_lines": sum(text.count("\n") for text in texts.values()),
    }
    lines = [f"Python lines: {result['python_lines']} (not a gate)"]
    lines.append(f"Complexity over {MAX_COMPLEXITY}: {len(scores)} functions")
    for key, (line, score) in sorted(scores.items(), key=lambda item: -item[1][1]):
        lines.append(f"  {score:4} {key.replace('::', f':{line} ')}")
    lines.append(f"Duplicate functions: {result['duplicate_lines']} removable lines")
    lines += [f"  {saved:4} {' = '.join(names)}" for saved, names in copies]
    lines.append(f"Unused outside tests: {len(dead)}")
    lines += [f"       {key.replace('::', f':{line} ')}" for key, line in sorted(dead.items())]
    lines.append(f"Fast tests: {sum(seconds for seconds, _ in tests):.1f} test-seconds")
    lines += [f"  {seconds:5.1f}s {place}" for seconds, place in tests if seconds >= SLOW_TEST_SECONDS]
    return result, lines


def regressions(now: dict, baseline: dict) -> list[str]:
    worse = []
    for key, score in now["complexity"].items():
        allowed = baseline["complexity"].get(key, MAX_COMPLEXITY)
        if score > allowed:
            worse.append(f"complexity of {key}: {score}, allowed {allowed}")
    if now["duplicate_lines"] > baseline["duplicate_lines"]:
        worse.append(f"duplicate lines: {now['duplicate_lines']}, was {baseline['duplicate_lines']}")
    worse += [f"unused: {key}" for key in now["unused"] if key not in baseline["unused"]]
    for key in ("test_cost", "slowest_test_cost"):
        if now[key] > baseline[key] * TIME_TOLERANCE:
            worse.append(f"{key}: {now[key]}, more than {TIME_TOLERANCE:g} times {baseline[key]}")
    return worse


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--junit", type=Path, help="xunit1 report of a finished fast-test run")
    parser.add_argument("--update", action="store_true", help="write this result as the baseline")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as temporary:
        report = args.junit or Path(temporary) / "tests.xml"
        if args.junit is None:
            command = [sys.executable, "-m", "pytest", *FAST_TESTS, f"--junitxml={report}"]
            if subprocess.run([*command, "-o", "junit_family=xunit1"], cwd=args.root).returncode:
                print("The fast tests failed, so nothing was measured", file=sys.stderr)
                return 1
        result, lines = measure(args.root, report)
    print("\n".join(lines))
    baseline = args.root / BASELINE
    if args.update:
        baseline.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {BASELINE}")
        return 0
    worse = regressions(result, json.loads(baseline.read_text(encoding="utf-8")))
    print("\n".join(["Worse than the baseline:", *worse] if worse else ["No regression."]))
    return 1 if worse else 0


if __name__ == "__main__":
    raise SystemExit(main())

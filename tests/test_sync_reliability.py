"""Plant the faults that the sync, deploy and health workflows must survive."""

import importlib.util
import io
import json
import re
import subprocess
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
TAINAN = "teacher_recruit_tainan"
TIMEOUT = (
    "Provider teacher_recruit_tainan discovery unavailable (<urlopen error GET "
    "https://qualify.tn.edu.tw/trexamps/: <urlopen error timed out>>); "
    "preserving existing provider state."
)


def _script(name):
    path = REPO_ROOT / ".github" / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


@pytest.fixture
def health(monkeypatch):
    module = _script("workflow_health")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    return module


def test_a_failed_read_is_retried_and_its_reason_printed(health, monkeypatch, capsys):
    answers = [
        subprocess.CalledProcessError(1, "gh", stderr="gh: Server Error (HTTP 502)"),
        SimpleNamespace(stdout='{"ok": true}'),
    ]

    def run(*_args, **_kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(health.subprocess, "run", run)
    assert health._gh_api("repos/o/r") == {"ok": True}
    assert "HTTP 502" in capsys.readouterr().err


@pytest.mark.parametrize(("status", "tries"), [("502", 3), ("404", 1)])
def test_a_lasting_read_error_still_fails(health, monkeypatch, status, tries):
    calls = []

    def run(*_args, **_kwargs):
        calls.append(1)
        raise subprocess.CalledProcessError(1, "gh", stderr=f"gh: no (HTTP {status})")

    monkeypatch.setattr(health.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        health._gh_api("repos/o/r")
    assert len(calls) == tries


def test_health_checkout_contains_every_file_the_audit_reads(health, tmp_path):
    checkout = _workflow("workflow-health.yml")["jobs"]["audit"]["steps"][0]["with"]
    cone = checkout.get("sparse-checkout-cone-mode", True)
    needed = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in (
            health.QUARANTINE_PATH,
            Path(health.__file__),
            WORKFLOWS / "ci.yml",
        )
    ]
    for path in needed:
        assert (REPO_ROOT / path).is_file(), path
    rules = tmp_path / "rules"
    rules.write_text(checkout["sparse-checkout"].rstrip() + "\n", encoding="utf-8")
    # Git itself decides which paths the workflow's patterns keep.
    kept = subprocess.run(
        ["git", "sparse-checkout", "check-rules", "--cone" if cone else "--no-cone",
         "--rules-file", str(rules)],
        input="\n".join(needed), capture_output=True, text=True, cwd=REPO_ROOT, check=True,
    ).stdout.splitlines()
    assert kept == needed

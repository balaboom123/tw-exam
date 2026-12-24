"""Plant the faults that the sync, deploy and health workflows must survive."""

import dataclasses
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

from app.models import ReviewItem
from app.review_queue import encode_review_queue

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


def _run_deploy(deploy_succeeds):
    """Walk the deploy steps; ``deploy_succeeds`` gets the seconds since the upload."""
    steps = _workflow("deploy-pages.yml")["jobs"]["deploy"]["steps"]
    upload = next(i for i, step in enumerate(steps) if "upload-pages-artifact" in step.get("uses", ""))
    clock, outcomes, job = 0.5, {}, True
    for step in steps[upload + 1:]:
        condition = step.get("if")
        if condition:
            wanted = re.fullmatch(r"\$\{\{ steps\.(\w+)\.outcome == 'failure' \}\}", condition)
            if outcomes.get(wanted[1]) != "failure":
                continue
        if "run" in step:
            clock += int(re.fullmatch(r"sleep (\d+)", step["run"])[1])
            continue
        assert step["with"]["artifact_name"] == steps[upload]["with"]["name"]
        ok = deploy_succeeds(clock)
        outcomes[step["id"]] = "success" if ok else "failure"
        job = job and (ok or step.get("continue-on-error", False))
    return job, outcomes


@pytest.mark.parametrize("delay", [0, 5, 45, 90])
def test_deploy_survives_a_late_artifact_listing(delay):
    succeeded, _ = _run_deploy(lambda clock: clock >= delay)
    assert succeeded


def test_deploy_tries_once_when_it_works_and_fails_on_a_lasting_error():
    assert _run_deploy(lambda clock: True) == (True, {"deploy_1": "success"})
    succeeded, outcomes = _run_deploy(lambda clock: False)
    assert not succeeded
    assert set(outcomes.values()) == {"failure"}


def test_a_later_sync_cannot_cancel_the_checks_of_an_earlier_one():
    concurrency = _workflow("ci.yml")["concurrency"]
    assert "github.event_name == 'workflow_run' && github.run_id ||" in concurrency["group"]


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
            health.OUTAGES_PATH,
            Path(health.__file__),
            WORKFLOWS / "ci.yml",
            health.PROVIDERS_DIR / "moex" / "sync-status.json",
            health.PROVIDERS_DIR / "moex" / "review-queue.json",
            health.SITE_PATH,
            REPO_ROOT / "app" / "review_queue.py",
            REPO_ROOT / "app" / "models.py",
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


def test_only_the_listed_failure_counts_as_a_known_outage(health):
    day = date(2027, 1, 31)
    assert health.is_known_outage(TAINAN, f"Loading\n{TIMEOUT}\n", day)
    assert not health.is_known_outage(TAINAN, TIMEOUT, date(2027, 2, 1))
    assert not health.is_known_outage(TAINAN, TIMEOUT.replace("timed out", "HTTP Error 403"), day)
    assert not health.is_known_outage(TAINAN, f"{TIMEOUT}\nTraceback: boom", day)
    assert not health.is_known_outage("twc_recruit", TIMEOUT, day)
    assert not health.is_known_outage(TAINAN, "", day)


def test_known_outage_command_decides_the_leg(health, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(health, "datetime", SimpleNamespace(
        now=lambda _zone: SimpleNamespace(date=lambda: date(2026, 12, 24))))
    log = tmp_path / "sync.log"
    command = ["known-outage", "--provider", TAINAN, "--log", str(log)]
    assert health.main(command) == 1
    log.write_text("Completed with 1 failure(s).", encoding="utf-8")
    assert health.main(command) == 1
    log.write_text(TIMEOUT, encoding="utf-8")
    assert health.main(command) == 0
    assert "::warning" in capsys.readouterr().out


def test_a_known_outage_keeps_the_leg_green_but_never_publishes():
    jobs = _workflow("_sync-provider.yml")["jobs"]
    sync = next(step for step in jobs["sync"]["steps"] if step.get("id") == "sync")
    assert "set -o pipefail" in sync["run"]
    assert jobs["sync"]["outputs"]["synced"] == "${{ steps.sync.outcome == 'success' }}"
    assert "needs.sync.outputs.synced == 'true'" in jobs["publish"]["if"]


def test_outages_are_reported_on_recovery_and_after_their_review_date(health, tmp_path):
    entry = {"provider_id": TAINAN, "error": "x", "since": "2026-11-09", "review_by": "2027-01-31"}
    listed = tmp_path / "outages.json"
    listed.write_text(json.dumps([entry]), encoding="utf-8")
    assert health.outage_findings(date(2027, 1, 31), listed, tmp_path) == []
    assert "review date has passed" in health.outage_findings(date(2027, 2, 1), listed, tmp_path)[0]
    status = tmp_path / TAINAN / "sync-status.json"
    status.parent.mkdir()
    status.write_text(json.dumps({"events": {"a": "2026-10-01T00:00:00Z"}}), encoding="utf-8")
    assert health.outage_findings(date(2026, 12, 24), listed, tmp_path) == []
    status.write_text(json.dumps({"events": {"a": "2026-12-25T00:00:00Z"}}), encoding="utf-8")
    assert "synced again on 2026-12-25" in health.outage_findings(date(2026, 12, 26), listed, tmp_path)[0]


def test_an_outage_review_opens_updates_and_closes_one_issue(health, monkeypatch):
    calls = []
    for name in ("_create_issue", "_replace_issue_body", "_close"):
        monkeypatch.setattr(health, name, lambda *args, name=name: calls.append((name, args[1])))
    for findings, existing in ((["a"], None), (["a"], {"number": 5, "body": "old"}), ([], {"number": 5})):
        monkeypatch.setattr(health, "outage_findings", lambda _today, findings=findings: findings)
        monkeypatch.setattr(health, "_open_health_issue", lambda *_args, existing=existing: existing)
        assert health.outage_reviews() == 0
    assert calls == [("_create_issue", "known-outage-review"), ("_replace_issue_body", 5), ("_close", 5)]
    assert "known-outage-review" in health.NON_WORKFLOW_ISSUES


def test_recent_papers_missing_from_the_site_are_listed(health, tmp_path):
    def queue(provider, *items):
        path = tmp_path / provider / "review-queue.json"
        path.parent.mkdir()
        reviews = [
            ReviewItem(**{
                field.name: "" for field in dataclasses.fields(ReviewItem)
            } | {"provider_id": provider, "raw_category": str(n), "source_exam_id": exam,
                 "raw_exam_name": "exam", "year_roc": year_roc, "bundle_id": bundle})
            for n, (exam, year_roc, bundle) in enumerate(items)
        ]
        path.write_text(json.dumps(encode_review_queue(reviews, provider)), encoding="utf-8")

    queue("moex", ("115200", 115, "held"), ("115200", 115, "held"), ("115110", 115, "live"),
          ("114040", 114, "held"), ("094231", 94, "held"))
    queue("sfi_cert", ("sfi", 115, "held"))
    site, quarantine = tmp_path / "site.json", tmp_path / "quarantine.json"
    site.write_text(json.dumps({"bundles": [{"id": "live"}]}), encoding="utf-8")
    quarantine.write_text(json.dumps({"quarantine": [{"provider_id": "sfi_cert"}]}), encoding="utf-8")
    assert health.held_papers(date(2026, 12, 24), tmp_path, site, quarantine) == [
        "`moex` 114040 exam: 1 group(s) waiting", "`moex` 115200 exam: 2 group(s) waiting",
    ]
    # An exam held in December is still listed in January.
    assert len(health.held_papers(date(2027, 1, 2), tmp_path, site, quarantine)) == 1


def test_a_newly_held_exam_is_announced_once(health, monkeypatch):
    calls, issue = [], {"value": None}
    monkeypatch.setattr(health, "_open_health_issue", lambda *_args: issue["value"])
    monkeypatch.setattr(health, "_create_issue", lambda _repo, name, body: (
        calls.append(("open", name)), issue.update(value={"number": 7, "body": body})))
    monkeypatch.setattr(health, "_replace_issue_body", lambda _repo, number, body: issue.update(value={"number": number, "body": body}))
    monkeypatch.setattr(health, "_comment", lambda _repo, _number, body: calls.append(("comment", body)))
    monkeypatch.setattr(health, "_close", lambda _repo, number, _body: calls.append(("close", number)))
    for held in (["exam A"], ["exam A"], ["exam A", "exam B"], ["exam B"], []):
        monkeypatch.setattr(health, "held_papers", lambda _today, held=held: held)
        assert health.held_paper_reviews() == 0
    assert calls == [
        ("open", "held-papers-review"),
        ("comment", "New since the last check:\n\n- exam B"),
        ("close", 7),
    ]
    assert "held-papers-review" in health.NON_WORKFLOW_ISSUES


def test_a_busy_run_is_compared_with_other_busy_runs(health, monkeypatch):
    idle, busy = frozenset({"probe"}), frozenset({"probe", "sync"})
    costs = {0: (30, busy), **dict.fromkeys(range(1, 15), (2, idle)),
             **dict.fromkeys(range(15, 18), (28, busy))}
    monkeypatch.setattr(health, "_run_cost", lambda _repository, run: costs[run["id"]])
    monkeypatch.setattr(health, "_complete_scope_runs", lambda *_args: ({"id": i} for i in costs))
    assert health._slow_run("o/r", 1, {"id": 0}) is None
    costs[0] = (90, busy)
    assert health._slow_run("o/r", 1, {"id": 0}) == (90, 28)
    costs[0] = (9, idle)
    assert health._slow_run("o/r", 1, {"id": 0}) == (9, 2)
    # Without enough similar runs, the plain comparison still raises the alarm.
    costs[0], costs[17] = (30, busy), (2, idle)
    assert health._slow_run("o/r", 1, {"id": 0}) == (30, 2)


@pytest.fixture
def live(monkeypatch):
    module = _script("live_check")
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    return module


def _zip(text="paper"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.txt", text)
    return buffer.getvalue()


def _site(files):
    bundles = [{"tag": "t-1", "asset": name} for name in sorted(files)]
    pages = {
        "https://x/s/": b'<script type="module" src="/s/assets/main-1.js"></script>',
        "https://x/s/assets/main-1.js": b"fetch(`/s/data/bundles-0a1b.json`)",
        "https://x/s/data/bundles-0a1b.json": json.dumps({"repo": "o/r", "bundles": bundles}).encode(),
    }
    return pages | {f"https://github.com/o/r/releases/download/t-1/{n}": c for n, c in files.items()}


@pytest.mark.parametrize("fault", ["none", "missing", "wrong bytes", "corrupt new file"])
def test_live_check_finds_a_broken_download(live, monkeypatch, fault):
    good = _zip()
    files = {"a.zip": good, "b.zip": good}
    digest = live.hashlib.sha256(good).hexdigest()
    inventory = {"assets": [{"asset_name": n, "checksum": digest} for n in files]}
    pages = _site(files)
    broken = "https://github.com/o/r/releases/download/t-1/b.zip"
    if fault == "missing":
        del pages[broken]
    elif fault == "wrong bytes":
        pages[broken] = _zip("other")
    elif fault == "corrupt new file":
        inventory["assets"].pop()
        pages[broken] = good.replace(b"paper", b"PAPER")

    def urlopen(url, timeout):
        if url not in pages:
            raise URLError("not found")
        return io.BytesIO(pages[url])

    monkeypatch.setattr(live, "urlopen", urlopen)
    assert live.check("https://x/s/", inventory, 30, 1) == (0 if fault == "none" else 1)


def test_live_check_fails_when_the_page_has_no_data(live, monkeypatch):
    monkeypatch.setattr(live, "fetch", lambda _url: b"<html></html>")
    with pytest.raises(ValueError, match="no bundle data"):
        live.live_feed("https://x/s/")


def test_live_check_rotates_through_every_download(live):
    feed = {"bundles": [
        {"tag": "t", "asset": f"{i}.zip", "parts": [{"tag": "t", "asset": f"{i}-p.zip"}]} for i in range(7)
    ]}
    seen = {item for day in range(5) for item in live.sample(feed, 3, day)}
    assert len(seen) == 14

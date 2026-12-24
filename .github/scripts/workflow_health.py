"""Report scheduled workflow health as GitHub issues.

Nothing in this repository used to react to a failed scheduled run, so
sync-incremental failed every week from 2026-07-13 to 2026-08-03 without
anyone learning of it while 86% of the published catalog went stale. The
daily audit keeps one open issue per unhealthy workflow and closes it after
a successful recovery. Repeated failures remain visible in Actions
without generating a fresh issue notification for every identical outcome.

Requires the gh CLI with GH_TOKEN set.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import partial
from itertools import islice
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from app.review_queue import decode_review_queue

WORKFLOWS_DIR = Path(__file__).resolve().parents[1] / "workflows"
QUARANTINE_PATH = (
    Path(__file__).resolve().parents[2] / "catalog" / "mappings" / "publication-quarantine.json"
)
QUARANTINE_ISSUE = "quarantine-review"
# Sources known to be down. A leg that fails with exactly the listed error stays
# green until its review date, so its group can still show a new failure.
OUTAGES_PATH = Path(__file__).resolve().parents[1] / "known-outages.json"
OUTAGE_ISSUE = "known-outage-review"
PROVIDERS_DIR = ROOT / "data" / "providers"
SITE_PATH = ROOT / "data" / "sites" / "default" / "frontend-bundles.json"
HELD_ISSUE = "held-papers-review"
SELF_WORKFLOW = "workflow-health.yml"
HEALTH_LABEL = "workflow-health"
# A short cancellation may be intentional deploy supersession. The daily audit
# reports cancellation only when its elapsed runtime reaches the job timeout.
UNHEALTHY_CONCLUSIONS = ("failure", "timed_out")
# Health issues that do not belong to a scheduled workflow and must survive
# orphan cleanup.
NON_WORKFLOW_ISSUES: tuple[str, ...] = (QUARANTINE_ISSUE, OUTAGE_ISSUE, HELD_ISSUE)


def _repository() -> str:
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repository:
        raise ValueError("GITHUB_REPOSITORY is not set")
    return repository


def _gh_api(path: str, *args: str) -> object:
    """Read one endpoint, retrying because a single failed read used to end the audit."""
    for wait in (5, 20, None):
        try:
            completed = subprocess.run(
                ["gh", "api", path, *args],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as error:
            message = (error.stderr or "").strip()
            print(f"gh api {path} failed: {message}", file=sys.stderr, flush=True)
            if wait is None or "HTTP 404" in message:
                raise
            time.sleep(wait)
        else:
            return json.loads(completed.stdout or "null")
    raise AssertionError("unreachable retry state")


def _issue_title(workflow: str) -> str:
    return f"Workflow health: {workflow}"


def _ensure_label(repository: str) -> None:
    # A missing label makes issue creation fail outright, and a health report
    # that cannot be filed is worse than a noisy one.
    try:
        _gh_api(f"repos/{repository}/labels/{HEALTH_LABEL}")
    except subprocess.CalledProcessError:
        subprocess.run(
            [
                "gh", "api", f"repos/{repository}/labels",
                "-f", f"name={HEALTH_LABEL}",
                "-f", "color=B60205",
                "-f", "description=Automated scheduled-workflow health reports",
            ],
            check=False,
            capture_output=True,
            text=True,
        )


def _open_health_issue(repository: str, workflow: str) -> dict | None:
    issues = _gh_api(
        f"repos/{repository}/issues",
        "-X", "GET",
        "-f", "state=open",
        "-f", f"labels={HEALTH_LABEL}",
        "-f", "per_page=100",
    )
    title = _issue_title(workflow)
    for issue in issues or []:
        if issue.get("title") == title and "pull_request" not in issue:
            return issue
    return None


def _create_issue(repository: str, workflow: str, body: str) -> None:
    _ensure_label(repository)
    subprocess.run(
        [
            "gh", "api", f"repos/{repository}/issues",
            "-f", f"title={_issue_title(workflow)}",
            "-f", f"body={body}",
            "-f", f"labels[]={HEALTH_LABEL}",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def _comment(repository: str, number: int, body: str) -> None:
    subprocess.run(
        ["gh", "api", f"repos/{repository}/issues/{number}/comments", "-f", f"body={body}"],
        check=True,
        capture_output=True,
        text=True,
    )


def _replace_issue_body(repository: str, number: int, body: str) -> None:
    subprocess.run(
        ["gh", "api", f"repos/{repository}/issues/{number}", "-X", "PATCH", "-f", f"body={body}"],
        check=True,
        capture_output=True,
        text=True,
    )


def _close(repository: str, number: int, body: str) -> None:
    _comment(repository, number, body)
    subprocess.run(
        ["gh", "api", f"repos/{repository}/issues/{number}", "-X", "PATCH", "-f", "state=closed"],
        check=True,
        capture_output=True,
        text=True,
    )


def close_orphaned_issues(repository: str, live_titles: set[str]) -> int:
    """Close health issues whose workflow no longer has a schedule in this tree."""
    prefix = _issue_title("")
    orphaned = []
    page = 1
    while True:
        issues = _gh_api(
            f"repos/{repository}/issues", "-X", "GET",
            "-f", "state=open", "-f", f"labels={HEALTH_LABEL}",
            "-f", "per_page=100", "-f", f"page={page}",
        ) or []
        for issue in issues:
            title = str(issue.get("title", ""))
            if "pull_request" in issue or not title.startswith(prefix) or title in live_titles:
                continue
            orphaned.append(issue)
        if len(issues) < 100:
            break
        page += 1
    for issue in orphaned:
        name = str(issue["title"]).removeprefix(prefix)
        _close(repository, issue["number"], f"`{name}` no longer exists as a scheduled workflow.")
    return len(orphaned)


def failed_job_names(repository: str, run: dict) -> list[str]:
    if "id" not in run:
        return []
    names = []
    page = 1
    while True:
        payload = _gh_api(
            f"repos/{repository}/actions/runs/{run['id']}/jobs",
            "-X", "GET", "-f", "per_page=100", "-f", f"page={page}",
        )
        jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
        names.extend(
            job["name"] for job in jobs
            if job.get("conclusion") in ("failure", "timed_out", "cancelled")
            and job.get("name")
        )
        if len(jobs) < 100:
            return names
        page += 1


def _is_staleness_issue(issue: dict) -> bool:
    return "has no successful" in str(issue.get("body", ""))


def _is_slow_issue(issue: dict) -> bool:
    return "exceeded 3 times its recent median" in str(issue.get("body", ""))


def report(workflow: str, conclusion: str, run_url: str) -> int:
    repository = _repository()
    existing = _open_health_issue(repository, workflow)

    if conclusion in UNHEALTHY_CONCLUSIONS:
        body = f"`{workflow}` concluded **{conclusion}**.\n\nRun: {run_url}"
        if existing is None:
            _create_issue(repository, workflow, body)
            print(f"opened health issue for {workflow}")
        else:
            print(
                f"health issue #{existing['number']} already tracks {workflow}; "
                "suppressed duplicate notification"
            )
        return 0

    if conclusion == "success" and existing is not None:
        _close(repository, existing["number"], f"`{workflow}` succeeded again.\n\nRun: {run_url}")
        print(f"closed health issue #{existing['number']} for {workflow}")
        return 0

    print(f"no health action for {workflow} ({conclusion})")
    return 0


def _interval_days(text: str) -> int:
    # A cron's cadence decides how long silence is allowed to mean nothing. The
    # fields are `minute hour day-of-month month day-of-week`, so a restricted
    # day-of-month runs monthly, a restricted day-of-week runs weekly, and
    # anything else runs at least daily. A workflow with several crons is only
    # as quiet as its most frequent one.
    intervals = []
    for line in text.splitlines():
        _, _, expression = line.partition("cron:")
        fields = expression.strip().strip("\"'").split()
        if len(fields) != 5:
            continue
        day_of_month, day_of_week = fields[2], fields[4]
        if day_of_month != "*":
            intervals.append(31)
        elif day_of_week != "*":
            intervals.append(7)
        else:
            intervals.append(1)
    return min(intervals, default=1)


def _scheduled_workflow_paths() -> dict[str, int]:
    # Read the checked-out workflow files rather than guessing from the API:
    # only a `schedule:` trigger makes a staleness window meaningful, and this
    # is the same source the workflow_run list is generated from. The value is
    # the workflow's cadence in days, which sets its staleness window.
    paths = {}
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        # This workflow is excluded for the same reason it is absent from its
        # own workflow_run list. Its staleness pass runs before that same run
        # can succeed, so it would report itself as never having succeeded, and
        # nothing would ever close the issue: recovery is only detected through
        # workflow_run, which it does not receive for itself.
        if path.name == SELF_WORKFLOW:
            continue
        text = path.read_text(encoding="utf-8")
        # CI has no schedule of its own; it follows the scheduled syncs.
        if "\n  schedule:\n" in text or "\n  workflow_run:\n" in text:
            paths[f".github/workflows/{path.name}"] = _interval_days(text)
    return paths


def _scheduled_workflow_names() -> set[str]:
    """Read names from scheduled files, including workflows disabled in GitHub."""
    names = set()
    for relative_path in _scheduled_workflow_paths():
        path = WORKFLOWS_DIR / Path(relative_path).name
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("name:"):
                name = line.partition(":")[2].strip().strip("\"'")
                if name:
                    names.add(name)
                    break
        else:
            raise ValueError(f"scheduled workflow has no top-level name: {path}")
    return names


def _scheduled_workflows(repository: str) -> list[dict]:
    # -X GET is load-bearing: gh turns a bare -f into a request body and posts it.
    payload = _gh_api(f"repos/{repository}/actions/workflows", "-X", "GET", "-f", "per_page=100")
    workflows = (payload or {}).get("workflows", [])
    scheduled = _scheduled_workflow_paths()
    return [
        {**w, "interval_days": scheduled[w["path"]],
         "timeout_minutes": _workflow_timeout_minutes(WORKFLOWS_DIR / Path(w["path"]).name)}
        for w in workflows
        if w.get("state") in ("active", "disabled_inactivity", "disabled_manually")
        and w.get("path") in scheduled
    ]


def _workflow_timeout_minutes(path: Path) -> int:
    budgets: list[int] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        for key in ("timeout-minutes:", "timeout_minutes:"):
            if key in line:
                value = line.partition(key)[2].strip()
                if value.isdecimal():
                    budgets.append(int(value))
    return max(budgets, default=120)


def _covers_provider_matrix(repository: str, run: dict) -> bool:
    if run.get("event") != "workflow_dispatch":
        return True
    page = 1
    saw_jobs = False
    while True:
        payload = _gh_api(
            f"repos/{repository}/actions/runs/{run['id']}/jobs",
            "-X", "GET", "-f", "per_page=100", "-f", f"page={page}",
        )
        jobs = (payload or {}).get("jobs", [])
        saw_jobs = saw_jobs or bool(jobs)
        if any(
            job.get("conclusion") == "skipped"
            and " / " in job.get("name", "")
            and job["name"].endswith(" sync")
            for job in jobs
        ):
            return False
        if len(jobs) < 100:
            return saw_jobs
        page += 1


def _complete_scope_runs(repository: str, workflow_id: int, status: str):
    """Exclude branch experiments and provider-only pilots from whole-workflow health."""
    page = 1
    while True:
        payload = _gh_api(
            f"repos/{repository}/actions/workflows/{workflow_id}/runs",
            "-X", "GET", "-f", f"status={status}", "-f", "branch=main",
            "-f", "per_page=100", "-f", f"page={page}",
        )
        runs = (payload or {}).get("workflow_runs", [])
        for run in runs:
            if _covers_provider_matrix(repository, run):
                yield run
        if len(runs) < 100:
            return
        page += 1


def _latest_run(repository: str, workflow_id: int) -> dict | None:
    return next(_complete_scope_runs(repository, workflow_id, "completed"), None)


def _cancelled_past_timeout(run: dict, timeout_minutes: int) -> bool:
    started = run.get("run_started_at") or run.get("created_at")
    finished = run.get("updated_at")
    if not started or not finished:
        return False
    start_time = datetime.fromisoformat(started.replace("Z", "+00:00"))
    finish_time = datetime.fromisoformat(finished.replace("Z", "+00:00"))
    return finish_time - start_time >= timedelta(minutes=timeout_minutes)


def _run_cost(repository: str, run: dict) -> tuple[float, frozenset[str]] | None:
    """Minutes the run's jobs spent executing, and the steps that ran.

    A job waiting on the shared site-publication group already has a start
    time, but none of its steps do. Measuring steps keeps a queued run, such
    as one behind a long audit, from looking slow.
    """
    payload = _gh_api(
        f"repos/{repository}/actions/runs/{run['id']}/jobs", "-X", "GET", "-f", "per_page=100"
    )
    total = 0.0
    executed = set()
    for job in (payload or {}).get("jobs", []):
        executed.update(
            step.get("name", "")
            for step in job.get("steps") or []
            if step.get("conclusion") != "skipped"
        )
        try:
            times = [
                (
                    datetime.fromisoformat(step["started_at"].replace("Z", "+00:00")),
                    datetime.fromisoformat(step["completed_at"].replace("Z", "+00:00")),
                )
                for step in job.get("steps") or []
                if step.get("started_at") and step.get("completed_at")
            ]
        except ValueError:
            return None
        if times:
            first, last = min(start for start, _ in times), max(end for _, end in times)
            total += (last - first).total_seconds()
    return (total / 60, frozenset(executed)) if total > 0 else None


def _slow_run(repository: str, workflow_id: int, run: dict) -> tuple[float, float] | None:
    current = _run_cost(repository, run)
    if current is None:
        return None
    duration, executed = current
    earlier = (
        previous_run
        for previous_run in _complete_scope_runs(repository, workflow_id, "success")
        if previous_run.get("id") != run.get("id")
    )
    with ThreadPoolExecutor(max_workers=10) as pool:
        previous = [cost for cost in pool.map(partial(_run_cost, repository), islice(earlier, 10)) if cost]
        if len(previous) < 3:
            return None
        baseline = median(minutes for minutes, _ in previous)
        if duration <= 3 * baseline:
            return None
        # Most checks find nothing and skip the heavy steps. Compare a run that
        # did the work with earlier runs that did the same work.
        previous += [cost for cost in pool.map(partial(_run_cost, repository), islice(earlier, 40)) if cost]
    alike = [minutes for minutes, steps in previous if steps == executed]
    if len(alike) >= 3:
        baseline = median(alike)
    return (duration, baseline) if duration > 3 * baseline else None


def audit_latest() -> int:
    """Inspect each scheduled workflow's latest completed run once per day."""
    repository = _repository()
    unhealthy = 0
    for workflow in _scheduled_workflows(repository):
        # Retain disabled schedules' staleness issues even if their last run
        # succeeded before the schedule stopped firing.
        if workflow.get("state", "active") != "active":
            continue
        name = workflow["name"]
        run = _latest_run(repository, workflow["id"])
        if run is None or run.get("status") not in (None, "completed"):
            continue
        conclusion = run.get("conclusion")
        existing = _open_health_issue(repository, name)
        if conclusion == "success":
            slow = _slow_run(repository, workflow["id"], run)
            if slow is not None:
                duration, baseline = slow
                body = (
                    f"`{name}` exceeded 3 times its recent median: its jobs ran "
                    f"{duration:.1f} minutes versus {baseline:.1f} minutes.\n\n"
                    f"Run: {run.get('html_url', '')}"
                )
                if existing is not None and not _is_slow_issue(existing):
                    _close(repository, existing["number"],
                           f"`{name}` succeeded again.\n\nRun: {run.get('html_url', '')}")
                    existing = None
                if existing is None:
                    _create_issue(repository, name, body)
                    print(f"opened slow-run issue for {name}")
                elif existing.get("body") != body:
                    _replace_issue_body(repository, existing["number"], body)
                    print(f"updated slow-run issue #{existing['number']} for {name}")
                else:
                    print(f"health issue #{existing['number']} already tracks slow {name}")
                unhealthy += 1
            elif existing is not None and not _is_staleness_issue(existing):
                _close(repository, existing["number"],
                       f"`{name}` succeeded again.\n\nRun: {run.get('html_url', '')}")
            continue
        if conclusion == "cancelled" and not _cancelled_past_timeout(
            run, workflow.get("timeout_minutes", 120)
        ):
            continue
        if conclusion not in (*UNHEALTHY_CONCLUSIONS, "cancelled"):
            continue
        unhealthy += 1
        legs = failed_job_names(repository, run)
        detail = ("\n\nFailed jobs:\n" + "\n".join(f"- `{leg}`" for leg in legs)) if legs else ""
        body = f"`{name}` concluded **{conclusion}**.{detail}\n\nRun: {run.get('html_url', '')}"
        if existing is None:
            _create_issue(repository, name, body)
            print(f"opened health issue for {name} ({conclusion})")
        elif existing.get("body") != body:
            # A recent success can resolve staleness even when a newer run
            # failed. Keep that current failure visible to the stale pass.
            _replace_issue_body(repository, existing["number"], body)
            print(f"updated health issue #{existing['number']} for {name} ({conclusion})")
        else:
            print(f"health issue #{existing['number']} already tracks {name}")
    print(f"{unhealthy} workflow(s) with an unhealthy latest run")
    return 0


def daily(max_age_days: int) -> int:
    audit_latest()
    return stale(max_age_days)


def _last_success(repository: str, workflow_id: int) -> datetime | None:
    run = next(_complete_scope_runs(repository, workflow_id, "success"), None)
    if run is None:
        return None
    return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))


def stale(max_age_days: int) -> int:
    repository = _repository()
    now = datetime.now(timezone.utc)
    unhealthy = 0

    for workflow in _scheduled_workflows(repository):
        name = workflow["name"]
        # A flat window cannot judge every cadence: audit-recent runs on the 1st
        # of the month, so a fixed 14 days marked it stale from the 15th onwards
        # every month no matter how healthy it was. Allow two missed runs, which
        # is exactly what 14 days already meant for the weekly syncs that make up
        # every other scheduled workflow here. Losing tightness on the monthly
        # one costs little: the latest-run audit reports outright failures
        # daily, and this pass catches schedules that stop firing at all.
        window = max(max_age_days, 2 * workflow["interval_days"])
        created = datetime.fromisoformat(
            str(workflow.get("created_at", "1970-01-01T00:00:00+00:00")).replace("Z", "+00:00")
        )
        if created > now - timedelta(days=window):
            existing = _open_health_issue(repository, name)
            if existing is not None and _is_staleness_issue(existing):
                _close(repository, existing["number"],
                       f"`{name}` is still inside its {window}-day first-run window.")
                print(f"closed premature staleness issue #{existing['number']} for {name}")
            print(f"{name} is younger than its {window}-day window; skipping staleness")
            continue
        last = _last_success(repository, workflow["id"])
        if last is not None and last >= now - timedelta(days=window):
            existing = _open_health_issue(repository, name)
            if existing is not None and _is_staleness_issue(existing):
                _close(
                    repository,
                    existing["number"],
                    f"`{name}` has a recent successful run again.",
                )
                print(f"closed obsolete staleness issue #{existing['number']} for {name}")
            continue

        age = "never" if last is None else f"{(now - last).days} days ago"
        body = (
            f"`{name}` has no successful run within the last {window} days "
            f"(last success: {age}).\n\n"
            "A scheduled sync that stops succeeding silently leaves the published catalog stale."
        )
        state = workflow.get("state", "active")
        if state != "active":
            body += (
                f"\n\nGitHub workflow state: `{state}`. Re-enable this workflow in "
                "Actions, then dispatch a full manual run on `main` to recover."
            )
        existing = _open_health_issue(repository, name)
        if existing is None:
            _create_issue(repository, name, body)
            print(f"opened staleness issue for {name}")
        else:
            print(f"staleness already tracked in #{existing['number']} for {name}")
        unhealthy += 1

    print(f"{unhealthy} workflow(s) without a recent successful scheduled run")
    return 0


def overdue_quarantine_reviews(today: date, path: Path = QUARANTINE_PATH) -> list[str]:
    document = json.loads(path.read_text(encoding="utf-8"))
    return sorted(
        entry["provider_id"]
        for entry in document.get("quarantine", [])
        if date.fromisoformat(entry["review_by"]) < today
    )


def is_known_outage(
    provider_id: str, log: str, today: date, path: Path = OUTAGES_PATH
) -> bool:
    """Whether a sync ended with exactly the failure listed for its provider."""
    last_line = (log.strip().splitlines() or [""])[-1]
    return any(
        entry["provider_id"] == provider_id
        and today <= date.fromisoformat(entry["review_by"])
        and last_line
        == f"Provider {provider_id} discovery unavailable ({entry['error']}); "
        "preserving existing provider state."
        for entry in json.loads(path.read_text(encoding="utf-8"))
    )


def outage_findings(
    today: date, path: Path = OUTAGES_PATH, providers_dir: Path = PROVIDERS_DIR
) -> list[str]:
    findings = []
    for entry in json.loads(path.read_text(encoding="utf-8")):
        provider_id = entry["provider_id"]
        status = providers_dir / provider_id / "sync-status.json"
        events = json.loads(status.read_text(encoding="utf-8"))["events"] if status.is_file() else {}
        synced = max(events.values(), default="")[:10]
        if synced > entry["since"]:
            findings.append(f"`{provider_id}` synced again on {synced}. Remove its entry.")
        elif date.fromisoformat(entry["review_by"]) < today:
            findings.append(
                f"`{provider_id}` has been down since {entry['since']} and its review date has "
                "passed. Its sync fails visibly until you set a new `review_by` or remove the entry."
            )
    return findings


def held_papers(
    today: date, providers_dir: Path = PROVIDERS_DIR, site_path: Path = SITE_PATH,
    quarantine_path: Path = QUARANTINE_PATH,
) -> list[str]:
    """Recent exams with papers that wait for a decision and are not on the site."""
    site = json.loads(site_path.read_text(encoding="utf-8"))
    published = {bundle["id"] for bundle in site["bundles"]}
    # A quarantined provider is withheld on purpose and has its own review date.
    withheld = {
        entry["provider_id"]
        for entry in json.loads(quarantine_path.read_text(encoding="utf-8")).get("quarantine", [])
    }
    held: Counter[tuple[str, str, str]] = Counter()
    for path in sorted(providers_dir.glob("*/review-queue.json")):
        provider_id = path.parent.name
        if provider_id in withheld:
            continue
        for item in decode_review_queue(json.loads(path.read_text(encoding="utf-8")), provider_id):
            # Older exams are a known backlog; ROC years start in 1912.
            if item.year_roc >= today.year - 1912 and item.bundle_id not in published:
                held[provider_id, item.source_exam_id, item.raw_exam_name] += 1
    return [
        f"`{provider_id}` {exam} {name}: {count} group(s) waiting"
        for (provider_id, exam, name), count in sorted(held.items())
    ]


def _keep_review_issue(name: str, body: str | None, resolved: str, *, announce: bool = False) -> int:
    """Keep one open issue while ``body`` has something to review."""
    repository = _repository()
    existing = _open_health_issue(repository, name)
    if body is None:
        if existing is not None:
            _close(repository, existing["number"], resolved)
    elif existing is None:
        _create_issue(repository, name, body)
    elif existing.get("body") != body:
        _replace_issue_body(repository, existing["number"], body)
        # An edited body notifies nobody, so new entries also get a comment.
        added = [line for line in body.splitlines() if line not in (existing.get("body") or "").splitlines()]
        if announce and added:
            _comment(repository, existing["number"], "New since the last check:\n\n" + "\n".join(added))
    return 0


def held_paper_reviews() -> int:
    held = held_papers(datetime.now(timezone.utc).date())
    body = (
        "These recent exams have papers that are stored but not on the site, because their "
        "category or level needs a decision:\n\n" + "\n".join(f"- {item}" for item in held)
        + "\n\nList the reasons with `uv run python -m app review-queue --provider <provider_id> "
        "--output .tmp/reviews.json`."
    ) if held else None
    return _keep_review_issue(HELD_ISSUE, body, "No recent paper is waiting for a decision.", announce=True)


def outage_reviews() -> int:
    findings = outage_findings(datetime.now(timezone.utc).date())
    body = "Review `.github/known-outages.json`:\n\n" + "\n".join(f"- {item}" for item in findings)
    return _keep_review_issue(OUTAGE_ISSUE, body if findings else None, "No known outage needs a review.")


def quarantine_reviews() -> int:
    overdue = overdue_quarantine_reviews(datetime.now(timezone.utc).date())
    body = (
        "Quarantine reviews are overdue for: "
        + ", ".join(f"`{provider}`" for provider in overdue)
        + ".\n\nRe-check each entry's evidence, then remove the entry or set a new "
        "`review_by` in `catalog/mappings/publication-quarantine.json`."
    )
    return _keep_review_issue(QUARANTINE_ISSUE, body if overdue else None, "No quarantine review is overdue.")


def housekeeping() -> int:
    repository = _repository()
    live = {_issue_title(name) for name in _scheduled_workflow_names()}
    live.update(_issue_title(name) for name in NON_WORKFLOW_ISSUES)
    closed = close_orphaned_issues(repository, live)
    print(f"closed {closed} issue(s) for workflows that no longer exist")
    quarantine_reviews()
    outage_reviews()
    held_paper_reviews()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    report_parser = sub.add_parser("report", help="File or resolve a health issue for one run")
    report_parser.add_argument("--workflow", required=True)
    report_parser.add_argument("--conclusion", required=True)
    report_parser.add_argument("--run-url", required=True)

    stale_parser = sub.add_parser("stale", help="Report scheduled workflows with no recent successful run")
    stale_parser.add_argument("--max-age-days", type=int, default=14)
    daily_parser = sub.add_parser("daily", help="Check latest outcomes and stale schedules")
    daily_parser.add_argument("--max-age-days", type=int, default=14)

    outage_parser = sub.add_parser("known-outage", help="Accept only a sync's listed outage")
    outage_parser.add_argument("--provider", required=True)
    outage_parser.add_argument("--log", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.command == "known-outage":
        log = args.log.read_text(encoding="utf-8") if args.log.is_file() else ""
        if not is_known_outage(args.provider, log, datetime.now(timezone.utc).date()):
            return 1
        print(f"::warning title=Known outage::{args.provider} is still down; its data is unchanged.")
        return 0
    if args.command == "report":
        return report(args.workflow, args.conclusion, args.run_url)
    if args.command == "daily":
        result = daily(args.max_age_days)
        housekeeping()
        return result
    return stale(args.max_age_days)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)

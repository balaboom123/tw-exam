import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sync_dates", ROOT / ".github/scripts/sync_dates.py")
sync_dates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync_dates)

PROVIDER = Path("data/providers/ceec_ast")


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def commit(root, message):
    git(root, "add", "data")
    git(root, "commit", "-qm", message)


def set_date(root, day):
    path = root / PROVIDER / "sync-status.json"
    path.write_text(json.dumps({"events": {"ast-115": f"2026-12-{day}T00:00:00Z"}}))
    return path


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / PROVIDER).mkdir(parents=True)
    git(root, "init", "-q")
    git(root, "config", "user.email", "dates-test@example.test")
    git(root, "config", "user.name", "Dates test")
    (root / PROVIDER / "index.json").write_text("{}")
    set_date(root, "01")
    commit(root, "baseline")
    (root / ".tmp").mkdir()
    (root / ".tmp/site-publish-plan.json").write_text(
        json.dumps({"affected_canonical_ids": [], "canonical_aliases": {}})
    )
    return root


def test_only_new_dates_count_as_unchanged(repo):
    set_date(repo, "08")
    assert sync_dates.record(repo, "ceec_ast") is False
    assert (repo / sync_dates.DATES).is_file()


@pytest.mark.parametrize("change", ["edited", "added", "deleted", "affected", "alias"])
def test_any_other_difference_needs_a_publication(repo, change):
    set_date(repo, "08")
    plan = {"affected_canonical_ids": [], "canonical_aliases": {}}
    if change == "edited":
        (repo / PROVIDER / "index.json").write_text('{"papers": 1}')
    elif change == "added":
        (repo / PROVIDER / "試題.json").write_text("{}")
    elif change == "deleted":
        (repo / PROVIDER / "index.json").unlink()
    elif change == "affected":
        plan["affected_canonical_ids"] = ["ceec-ast"]
    else:
        plan["canonical_aliases"] = {"ceec-ast": ["old"]}
    (repo / ".tmp/site-publish-plan.json").write_text(json.dumps(plan))
    assert sync_dates.record(repo, "ceec_ast") is True
    assert not (repo / sync_dates.DATES).exists()


def recorded(repo, tmp_path, *days):
    dates = tmp_path / "dates"
    for day in days:
        set_date(repo, day)
        assert sync_dates.record(repo, "ceec_ast") is False
        target = dates / f"attempt-{day}/sync-dates.json"
        target.parent.mkdir(parents=True)
        (repo / sync_dates.DATES).rename(target)
    git(repo, "checkout", "-q", "--", "data")
    return dates


def test_apply_writes_the_newest_date_and_an_empty_plan(repo, tmp_path):
    dates = recorded(repo, tmp_path, "09", "08")
    assert sync_dates.apply(repo, dates) == ["ceec_ast"]
    assert "2026-12-09" in (repo / PROVIDER / "sync-status.json").read_text()
    assert git(repo, "diff", "--name-only") == f"{PROVIDER}/sync-status.json"
    plan = json.loads((repo / ".tmp/site-publish-plan.json").read_text())
    assert plan["affected_canonical_ids"] == []


def test_apply_keeps_a_newer_sync_of_the_same_provider(repo, tmp_path):
    dates = recorded(repo, tmp_path, "08")
    set_date(repo, "10")
    commit(repo, "newer sync")
    assert sync_dates.apply(repo, dates) == []
    assert "2026-12-10" in (repo / PROVIDER / "sync-status.json").read_text()


def test_apply_fails_when_the_baseline_is_unavailable(repo, tmp_path):
    dates = recorded(repo, tmp_path, "08")
    path = next(dates.rglob("*.json"))
    path.write_text(json.dumps({**json.loads(path.read_text()), "base": "0" * 40}))
    with pytest.raises(subprocess.CalledProcessError):
        sync_dates.apply(repo, dates)


def test_apply_accepts_a_group_in_which_everything_changed(repo, tmp_path):
    (tmp_path / "none").mkdir()
    assert sync_dates.apply(repo, tmp_path / "none") == []

"""Batch the sync dates of providers whose sources had not changed.

``record`` runs after one provider's sync, ``apply`` once after the whole group.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app.providers.registry import get_provider  # noqa: E402 - bootstrap repository imports

PLAN = Path(".tmp/site-publish-plan.json")
DATES = Path(".tmp/sync-dates.json")


def status_path(provider_id: str) -> str:
    get_provider(provider_id)
    return f"data/providers/{provider_id}/sync-status.json"


def record(repo_root: Path, provider_id: str) -> bool:
    """Return whether the sync changed anything besides its own dates."""
    status = status_path(provider_id)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo_root, check=True, capture_output=True, text=True
        ).stdout

    listing = git(
        "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--",
        f"data/providers/{provider_id}",
    )
    plan = json.loads((repo_root / PLAN).read_text(encoding="utf-8"))
    if (
        {entry[3:] for entry in listing.split("\0") if entry} - {status}
        or plan["affected_canonical_ids"]
        or plan["canonical_aliases"]
    ):
        return True
    payload = {
        "provider_id": provider_id,
        "base": git("rev-parse", "HEAD").strip(),
        "status": (repo_root / status).read_text(encoding="utf-8"),
    }
    (repo_root / DATES).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return False


def apply(repo_root: Path, dates: Path) -> list[str]:
    """Write each recorded date and an empty publication plan; return the providers."""
    applied = {}
    for path in dates.rglob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        provider_id, base = payload["provider_id"], payload["base"]
        status = status_path(provider_id)
        if not re.fullmatch(r"[0-9a-f]{40}", base):
            raise ValueError("Sync baseline must be a full git commit SHA")
        result = subprocess.run(
            ["git", "diff", "--quiet", base, "HEAD", "--", f"data/providers/{provider_id}"],
            cwd=repo_root, check=False,
        )
        if result.returncode == 1:
            print(f"{provider_id} changed after this sync started; keeping the newer state")
            continue
        result.check_returncode()
        checked = max(json.loads(payload["status"])["events"].values(), default="")
        # A retried run leaves one record per attempt.
        if checked >= applied.get(provider_id, ""):
            (repo_root / status).write_text(payload["status"], encoding="utf-8")
            applied[provider_id] = checked
    if applied:
        plan = {"site_id": "default", "affected_canonical_ids": [], "canonical_aliases": {}}
        (repo_root / PLAN).parent.mkdir(exist_ok=True)
        (repo_root / PLAN).write_text(json.dumps(plan), encoding="utf-8")
    return sorted(applied)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("record").add_argument("--provider", required=True)
    commands.add_parser("apply").add_argument("--dates", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "record":
        output = f"changed={'true' if record(ROOT, args.provider) else 'false'}\n"
    else:
        output = f"paths={' '.join(f'data/providers/{p}' for p in apply(ROOT, args.dates))}\n"
    print(output, end="")
    if output_file := os.environ.get("GITHUB_OUTPUT"):
        with Path(output_file).open("a", encoding="utf-8") as stream:
            stream.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

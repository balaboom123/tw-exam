"""Use the live site as a visitor would: open it, then download a rotating sample of ZIPs."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
SITE = "https://balaboom123.github.io/tw-exam/"


def fetch(url: str) -> bytes:
    for wait in (5, 20, None):
        try:
            with urlopen(url, timeout=60) as response:
                return response.read()
        except OSError as error:
            if wait is None:
                raise
            print(f"{url}: {error}; trying again", flush=True)
            time.sleep(wait)
    raise AssertionError("unreachable retry state")


def live_feed(site: str) -> dict:
    """Follow the page to its script and the script to its data, as a browser does."""
    page = fetch(site).decode("utf-8")
    for script in re.findall(r'<script[^>]+src="([^"]+\.js)"', page):
        found = re.search(r"[\w/.-]*data/bundles-[0-9a-f]+\.json", fetch(urljoin(site, script)).decode("utf-8"))
        if found:
            return json.loads(fetch(urljoin(site, found[0])))
    raise ValueError("The live page leads to no bundle data")


def sample(feed: dict, size: int, day: int) -> list[tuple[str, str]]:
    """Take the day's slice, so consecutive days walk through every download."""
    downloads = sorted({
        (item["tag"], item["asset"])
        for bundle in feed["bundles"]
        for item in [bundle, *bundle.get("parts", [])]
    })
    if not downloads:
        raise ValueError("The live site lists no downloads")
    start = day * size % len(downloads)
    return (downloads + downloads)[start:start + min(size, len(downloads))]


def problem(content: bytes, checksum: str | None) -> str | None:
    if checksum is not None:
        actual = hashlib.sha256(content).hexdigest()
        return None if actual == checksum else f"checksum {actual} differs from {checksum}"
    # A sync can replace a ZIP minutes before the site follows; check the bytes alone.
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            broken = archive.testzip()
    except zipfile.BadZipFile as error:
        return str(error)
    return f"{broken} is corrupt" if broken else None


def check(site: str, inventory: dict, size: int, day: int) -> int:
    checksums = {asset["asset_name"]: asset["checksum"] for asset in inventory["assets"]}
    feed = live_feed(site)
    failures = 0
    chosen = sample(feed, size, day)
    for tag, asset in chosen:
        url = f"https://github.com/{feed['repo']}/releases/download/{quote(tag)}/{quote(asset)}"
        try:
            found = problem(fetch(url), checksums.get(asset))
        except OSError as error:
            found = str(error)
        if found:
            failures += 1
            print(f"::error::{url}: {found}")
    print(f"{len(chosen) - failures} of {len(chosen)} downloads work; the site lists {len(feed['bundles'])} bundles")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", default=SITE)
    parser.add_argument("--sample", type=int, default=30)
    args = parser.parse_args()
    inventory = json.loads((ROOT / "data/sites/default/release-assets.json").read_text(encoding="utf-8"))
    return check(args.site, inventory, args.sample, datetime.now(timezone.utc).toordinal())


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
import sys
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.bundler import public_bundle_ids, public_bundle_ids_from_indexes, validate_public_materials
from app.classification import NOT_APPLICABLE, STAGE_IDS, TRACK_TITLED_PROVIDERS
from app.coverage_exceptions import failure_exception_for, load_coverage_exceptions
from app.paths import provider_paths
from app.models import to_plain_data
from app.publisher import load_site_catalog, load_site_provider_indexes
from app.provider_index import PAPER_BUNDLE_ID, PAPER_CANONICAL_ID, PAPER_SOURCE_EXAM_ID, indexed_material_summaries
from app.provenance import project_provenance
from app.site_registry import get_site_config
from app.source_inventory import validate_source_inventory
from app.source_revisions import load_source_revisions
from app.source_material import MaterialSummary, material_summary
from app.state import load_provider_failures

GENERIC_SUBJECT_PREFIXES = tuple(
    sorted(f"{provider.replace('_', '-')}-" for provider in TRACK_TITLED_PROVIDERS)
)


def fail(message: str) -> None:
    raise ValueError(message)


def load_json(path: Path, *, repo_root: Path = ROOT):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"invalid JSON {path.relative_to(repo_root)}: {exc}")


def validate_provider_site_coverage(site_bundle_ids: set[str], *, repo_root: Path = ROOT) -> None:
    site_config = get_site_config("default")
    unresolved_failures = []
    for provider_id in site_config.provider_ids:
        provider = provider_paths(repo_root, provider_id)
        if not provider.data_dir.exists():
            continue
        load_source_revisions(provider)
        provider_failures = load_provider_failures(provider)
        exceptions = load_coverage_exceptions(repo_root, provider_id)
        unresolved_failures.extend(
            (provider_id, failure)
            for failure in provider_failures
            if failure_exception_for(provider_id, failure, exceptions) is None
        )
    if unresolved_failures:
        details = ", ".join(
            f"{provider_id}:{failure.stage}:{failure.source_exam_id}"
            for provider_id, failure in unresolved_failures[:5]
        )
        suffix = " ..." if len(unresolved_failures) > 5 else ""
        fail(
            f"provider state contains {len(unresolved_failures)} unresolved sync failures "
            f"({details}{suffix})"
        )

    indexes = load_site_provider_indexes(repo_root, site_id=site_config.site_id)
    if indexes is None:
        normalized, _all_failures = load_site_catalog(repo_root, site_id=site_config.site_id)
        expected_ids = public_bundle_ids(
            normalized,
            min_years=site_config.public_min_years,
            min_years_by_canonical_prefix=site_config.public_min_years_by_canonical_prefix,
        )
    else:
        expected_ids = public_bundle_ids_from_indexes(
            indexes,
            min_years=site_config.public_min_years,
            min_years_by_canonical_prefix=site_config.public_min_years_by_canonical_prefix,
        )
    missing = sorted(expected_ids - site_bundle_ids)
    extra = sorted(site_bundle_ids - expected_ids)
    if missing or extra:
        samples = []
        if missing:
            samples.append(f"missing={len(missing)} ({', '.join(missing[:5])})")
        if extra:
            samples.append(f"extra={len(extra)} ({', '.join(extra[:5])})")
        fail("normalized catalog and public site eligibility differ: " + "; ".join(samples))


def validate_distinct_track_titles(rows):
    tracks_by_title = defaultdict(set)
    for row in rows:
        if row["id"].startswith(GENERIC_SUBJECT_PREFIXES):
            key = (row.get("seriesId"), row.get("levelId"), row["name"])
            tracks_by_title[key].add(row.get("trackId"))
    ambiguous = [key[2] for key, tracks in tracks_by_title.items() if len(tracks) > 1]
    if ambiguous:
        fail("different subject/occupation tracks share a public title: " + ", ".join(ambiguous))


def validate_readable_titles(rows):
    # Source-derived variants come from the feed's identity facets. Internal
    # labels appear as title/variant components; natural source English (even
    # "English pretest" or cross-platform) is valid within a readable label.
    identifiers = set(STAGE_IDS)
    for row in rows:
        identifiers.update(row.get("variantIds", []))
        if stage_id := row.get("stageId"):
            identifiers.add(stage_id)
    identifiers.discard(NOT_APPLICABLE)
    leaked = [
        row["name"] for row in rows
        if any(part.strip() in identifiers for part in re.split(r"[｜、]", row["name"]))
    ]
    if leaked:
        fail(
            f"{len(leaked)} public titles expose internal identifiers: "
            + ", ".join(leaked[:5])
        )


def validate_matching_assets(site_rows, release_rows):
    published = {row["asset_name"]: (row["release_tag"], row["checksum"]) for row in site_rows}
    mismatched = [
        row["asset_name"] for row in release_rows
        if (row.get("release_tag"), row.get("checksum")) != published[row["asset_name"]]
    ]
    if mismatched:
        fail(
            f"{len(mismatched)} assets have another release or checksum in the release inventory "
            "than in the site publication: " + ", ".join(mismatched[:5])
        )


def validate_site_rows(site_rows: list[dict], *, site_version: int) -> tuple[list[str], dict[str, list[dict]]]:
    """Check each site bundle; return the asset names and the parts of each logical bundle."""
    site_asset_names = []
    site_parts = defaultdict(list)
    for index, row in enumerate(site_rows):
        prefix = f"site bundle {index}"
        required = ("bundle_id", "canonical_name", "years", "file_count", "asset_name", "release_tag", "download_url", "checksum", "classification_confidence")
        for key in required:
            if key not in row:
                fail(f"{prefix} missing {key}")
        bundle_id = row["bundle_id"]
        if not isinstance(bundle_id, str) or not bundle_id:
            fail(f"{prefix} has an invalid bundle_id")
        site_parts[bundle_id].append(row)
        summary = material_summary(row.get("source_material"))
        if type(row.get("schema_version")) is not int or row["schema_version"] != (3 if summary is not None else 2):
            fail(f"{prefix} has an invalid material record version")
        if summary is not None and site_version != 3:
            fail(f"{prefix} requires site inventory v3")
        if summary is not None and row["years"] != summary.years:
            fail(f"{prefix} years differ from reviewed material dates")
        if not isinstance(row["years"], list) or any(type(year) is not int for year in row["years"]) or (not row["years"] and summary is None):
            fail(f"{prefix} has no years")
        if type(row["file_count"]) is not int or row["file_count"] < 1:
            fail(f"{prefix} has an invalid file_count")
        if row["classification_confidence"] not in {"high", "medium"}:
            fail(f"{prefix} is not launch-safe: confidence={row['classification_confidence']}")
        for field in ("search_aliases", "subject_labels"):
            values = row.get(field, [])
            if not isinstance(values, list) or any(not isinstance(value, str) or "\n" in value or len(value) > 120 for value in values):
                fail(f"{prefix} has invalid {field}")
            if len(values) != len(set(values)):
                fail(f"{prefix} has duplicate {field}")
        if bundle_id.startswith(GENERIC_SUBJECT_PREFIXES) and not row.get("subject_labels"):
            fail(f"{prefix} has no subject label for a generic bundle")
        asset_name = row["asset_name"]
        if not isinstance(asset_name, str) or not asset_name.endswith(".zip"):
            fail(f"{prefix} has an invalid asset_name")
        site_asset_names.append(asset_name)
        if not isinstance(row["download_url"], str) or not row["download_url"].startswith("https://github.com/"):
            fail(f"{prefix} has an invalid download_url")
        if unquote(urlparse(row["download_url"]).path).rsplit("/", 1)[-1] != asset_name:
            fail(f"{prefix} download URL does not target its asset")
    return site_asset_names, site_parts


def validate_feed_rows(
    feed_rows: list[dict], site_parts: dict[str, list[dict]], expected_materials: dict, provenance: dict
) -> None:
    feed_ids = []
    for index, row in enumerate(feed_rows):
        prefix = f"frontend bundle {index}"
        for key in ("id", "name", "years", "fileCount", "url"):
            if key not in row:
                fail(f"{prefix} missing {key}")
        bundle_id = row["id"]
        expected = provenance.get(bundle_id, {})
        for field in ("sources", "updated"):
            if row.get(field) != expected.get(field):
                fail(f"{prefix} {field} differs from reviewed sources and successful sync receipts")
        feed_ids.append(bundle_id)
        if bundle_id not in site_parts:
            fail(f"{prefix} is not present in site publication")
        parts = site_parts[bundle_id]
        summaries = [material_summary(part.get("source_material")) for part in parts]
        reviewed = [summary for summary in summaries if summary is not None]
        if reviewed and len(reviewed) != len(parts):
            fail(f"{prefix} mixes legacy and reviewed material parts")
        summary = MaterialSummary.combine(reviewed) if reviewed else None
        if summary != expected_materials.get(bundle_id):
            fail(f"{prefix} material facts differ from retained provider evidence")
        if row.get("sourceMaterial") != to_plain_data(summary):
            fail(f"{prefix} material facts differ from site publication")
        years = sorted({year for part in parts for year in part["years"]}, reverse=True)
        if row["years"] != years or row["fileCount"] != sum(part["file_count"] for part in parts):
            fail(f"{prefix} years or file count differ from site publication")
        if not isinstance(row["searchAliases"], list) or not row["searchAliases"]:
            fail(f"{prefix} has no search aliases")
        if bundle_id.startswith(GENERIC_SUBJECT_PREFIXES) and not row.get("subjectLabels"):
            fail(f"{prefix} has no subject labels for a generic bundle")
    if len(feed_ids) != len(set(feed_ids)):
        fail("frontend feed contains duplicate logical bundle IDs")
    if set(feed_ids) != set(site_parts):
        fail("frontend feed and site publication logical bundle sets differ")


def validate_publication(repo_root: Path = ROOT) -> tuple[int, int, int]:
    site_dir = repo_root / "data" / "sites" / "default"
    site = load_json(site_dir / "bundles.json", repo_root=repo_root)
    feed = load_json(site_dir / "frontend-bundles.json", repo_root=repo_root)
    release = load_json(site_dir / "release-assets.json", repo_root=repo_root)

    for label, payload in (("site", site), ("frontend", feed), ("release", release)):
        versions = {2, 3}
        if type(payload.get("schema_version")) is not int or payload["schema_version"] not in versions:
            fail(f"{label} payload has an unsupported schema_version")
        if payload.get("catalog_version") != "exam-identity-v2":
            fail(f"{label} payload is missing catalog_version exam-identity-v2")
        if payload.get("site_id") != "default":
            fail(f"{label} payload is not for the default site")
    if site["schema_version"] != feed["schema_version"]:
        fail("site and frontend feed versions differ")

    site_rows = site.get("bundles")
    feed_rows = feed.get("bundles")
    release_rows = release.get("assets")
    if not all(isinstance(rows, list) for rows in (site_rows, feed_rows, release_rows)):
        fail("publication payload arrays are missing")

    site_asset_names, site_parts = validate_site_rows(site_rows, site_version=site["schema_version"])
    site_bundle_ids = set(site_parts)
    if len(site_asset_names) != len(set(site_asset_names)):
        fail("site publication contains duplicate asset names")

    from dataclasses import asdict
    from app.retained_downloads import load_retained_downloads, release_download_records
    from app.paths import site_paths

    retained = load_retained_downloads(site_paths(repo_root, "default"))
    if release.get("retained_downloads", []) != [asdict(download) for download in retained]:
        fail("Release retained downloads differ from the frozen site-owned inventory")
    all_downloads = release_download_records(site_dir / "release-assets.json")
    if any(download.asset_name in site_asset_names for download in retained):
        fail("Retained historical downloads cannot alias current primary bundles")
    release_asset_names = []
    release_counts = Counter()
    for index, row in enumerate(release_rows):
        if not isinstance(row.get("asset_name"), str) or not row["asset_name"].endswith(".zip"):
            fail(f"release asset {index} has an invalid asset_name")
        release_asset_names.append(row["asset_name"])
        release_counts[row.get("release_tag", "")] += 1
    if set(release_asset_names) != set(site_asset_names):
        fail("release inventory and site publication asset sets differ")
    validate_matching_assets(site_rows, release_rows)
    if len(release_asset_names) != len(set(release_asset_names)):
        fail("release inventory contains duplicate asset names")
    release_counts = Counter(row["release_tag"] for row in all_downloads)
    if any(not tag or count > 900 for tag, count in release_counts.items()):
        fail(f"release shard safety target exceeded: {dict(release_counts)}")

    validate_provider_site_coverage(site_bundle_ids, repo_root=repo_root)
    validate_source_inventory(repo_root, site_id="default")

    events_by_bundle = defaultdict(set)
    indexes = load_site_provider_indexes(repo_root, site_id="default")
    if indexes is None:
        catalog, _ = load_site_catalog(repo_root, site_id="default")
        for paper in catalog.papers:
            events_by_bundle[paper.bundle_id or paper.canonical_id].add((paper.provider_id, paper.source_exam_id))
        expected_materials = validate_public_materials(catalog.papers)
    else:
        expected_materials = indexed_material_summaries(indexes)
        for provider in indexes:
            for paper in provider["papers"]:
                bundle_id = provider["bundle_ids"][paper[PAPER_BUNDLE_ID]] or provider["canonical_ids"][paper[PAPER_CANONICAL_ID]]
                events_by_bundle[bundle_id].add((provider["provider_id"], paper[PAPER_SOURCE_EXAM_ID]))
    provenance = project_provenance(repo_root, events_by_bundle)

    validate_feed_rows(feed_rows, site_parts, expected_materials, provenance)
    validate_distinct_track_titles(feed_rows)
    validate_readable_titles(feed_rows)
    return len(site_rows), len(feed_rows), len(all_downloads)


def validate_catalog_and_schema_json_syntax(repo_root: Path = ROOT) -> int:
    paths = sorted((repo_root / "schemas").rglob("*.json"))
    paths += sorted((repo_root / "catalog").rglob("*.json"))
    for path in paths:
        load_json(path, repo_root=repo_root)
    return len(paths)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Validate a site's checked-in publication state")
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        site_count, feed_count, release_count = validate_publication(args.repo_root)
        syntax_file_count = validate_catalog_and_schema_json_syntax(args.repo_root)
    except ValueError as exc:
        print(f"publication validation failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(
        f"validated {site_count} site bundles, {feed_count} frontend bundles, {release_count} release assets, "
        f"and parsed {syntax_file_count} schema/catalog JSON files"
    )

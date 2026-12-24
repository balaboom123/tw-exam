from __future__ import annotations

import argparse
import gc
import json
import subprocess
import time
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

from app.archive_audit import (
    audit_site_archives,
    isolate_unreferenced_archives,
    prune_redundant_archives,
)
from app.audit import (
    audit_exit_code,
    build_catalog_audit,
    build_release_plan,
    write_catalog_audit,
    write_release_plan,
)
from app.bundler import build_bundles, public_bundle_ids
from app.coverage_exceptions import failure_exception_for, load_coverage_exceptions
from app.history_audit import (
    build_history_coverage_audit,
    history_audit_exit_code,
    write_history_coverage_audit,
)
from app.manifest import (
    SourceManifest,
    load_source_manifest,
    source_manifest_from_data,
    write_source_manifest,
)
from app.mirror_repair import repair_mirror_collisions
from app.models import (
    BundleAsset,
    ExamOption,
    NormalizedCatalog,
    NormalizedPaper,
    ReviewItem,
    SourceExamPage,
    SyncFailure,
    to_plain_data,
)
from app.normalizer import load_alias_rules, renormalize_catalog
from app.paths import ProviderPaths, provider_paths, site_paths
from app.probe import hash_exam_codes, probe_latest
from app.provenance import record_successful_sync
from app.providers.base import HELD_SOURCE_FILE_SIGNATURES, SourceProvider, UnreviewedSourceFile
from app.providers.moex.client import make_result_url, make_year_search_url, year_ad_from_code
from app.providers.registry import get_provider
from app.publisher import publish_site, write_data_files, write_provider_state
from app.review_queue import decode_review_queue
from app.site_registry import get_site_config
from app.state import (
    load_existing_state,
    load_provider_state,
    load_site_bundles,
    merge_incremental_state,
    merge_targeted_state,
)
from app.storage import MirrorStore
from app.sync import restore_catalog_files, retry_network, sync_exam_pages


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _discover_years(client: SourceProvider, years: list[int] | None) -> list[int]:
    if years:
        return years
    return client.discover_available_years()


def _latest_years(client: SourceProvider, count: int) -> list[int]:
    return sorted(client.discover_available_years(), reverse=True)[:count]


def _provider_for_args(
    args: argparse.Namespace, client: SourceProvider | None = None
) -> SourceProvider:
    return client or get_provider(getattr(args, "provider", None) or "moex")


def _provider_id_for_args(args: argparse.Namespace, client: SourceProvider) -> str:
    return getattr(client, "provider_id", getattr(args, "provider", None) or "moex")


def _provider_for_targeted_probe(
    args: argparse.Namespace,
    probe: dict[str, Any],
    client: SourceProvider | None = None,
) -> tuple[SourceProvider, str]:
    probe_provider_id = str(probe.get("provider_id") or "")
    if client is not None:
        client_provider_id = _provider_id_for_args(args, client)
        if probe_provider_id and client_provider_id != probe_provider_id:
            raise ValueError(
                f"Probe provider mismatch: probe declares {probe_provider_id}, "
                f"but targeted sync client is {client_provider_id}"
            )
        return client, probe_provider_id or client_provider_id

    if probe_provider_id:
        arg_provider_id = getattr(args, "provider", None)
        if arg_provider_id is not None and arg_provider_id != probe_provider_id:
            raise ValueError(
                f"Probe provider mismatch: probe declares "
                f"{probe_provider_id}, but --provider is {arg_provider_id}"
            )
        return get_provider(probe_provider_id), probe_provider_id

    resolved_client = _provider_for_args(args, client)
    return resolved_client, _provider_id_for_args(args, resolved_client)


def _provider_state_paths(data_dir: Path, mirror_dir: Path, provider_id: str) -> ProviderPaths:
    provider_data_dir = data_dir / "providers" / provider_id
    return ProviderPaths(
        provider_id=provider_id,
        data_dir=provider_data_dir,
        exams_dir=provider_data_dir / "exams",
        papers_dir=provider_data_dir / "papers",
        index_path=provider_data_dir / "index.json",
        review_queue_path=provider_data_dir / "review-queue.json",
        sync_failures_path=provider_data_dir / "sync-failures.json",
        aliases_path=provider_data_dir / "aliases.json",
        source_manifest_path=provider_data_dir / "source-manifest.json",
        sync_status_path=provider_data_dir / "sync-status.json",
        mirror_dir=mirror_dir / "providers" / provider_id,
    )


def _provider_manifest_from_probe(probe: dict[str, Any]) -> SourceManifest | None:
    updated_manifest = probe.get("updated_manifest")
    if isinstance(updated_manifest, dict):
        return source_manifest_from_data(updated_manifest)
    return None


def _resolve_probe_manifest_path(args: argparse.Namespace, provider_id: str) -> Path:
    if args.manifest is not None:
        return cast(Path, args.manifest)
    return (
        cast(Path, args.output).parent.parent
        / "data"
        / "providers"
        / provider_id
        / "source-manifest.json"
    )


def _resolve_sync_manifest_path(args: argparse.Namespace, provider_id: str) -> Path:
    if args.manifest is not None:
        return cast(Path, args.manifest)
    return _provider_state_paths(args.data_dir, args.mirror_dir, provider_id).source_manifest_path


def _supports_probe_manifest(provider_id: str, client: SourceProvider) -> bool:
    return provider_id == "moex" or (
        callable(getattr(client, "build_probe_year_url", None))
        and callable(getattr(client, "build_probe_exam_url", None))
    )


def _targeted_exam_codes_from_probe(
    probe: dict[str, Any], provider_id: str
) -> list[tuple[str, int]]:
    changed_exam_codes = list(probe.get("changed_exam_codes", []))
    exam_years = {code: int(year) for code, year in probe.get("exam_years", {}).items()}
    resolved_exam_codes: list[tuple[str, int]] = []
    missing_years: list[str] = []
    for code in changed_exam_codes:
        year_ad = exam_years.get(code)
        if year_ad is None:
            if provider_id == "moex":
                year_ad = year_ad_from_code(code)
            else:
                missing_years.append(code)
                continue
        resolved_exam_codes.append((code, year_ad))
    if missing_years:
        joined_codes = ", ".join(sorted(missing_years))
        raise ValueError(f"Probe exam_years is required for provider {provider_id}: {joined_codes}")
    return resolved_exam_codes


def _resolve_discovery_manifest_path(args: argparse.Namespace, provider_id: str) -> Path:
    if args.manifest is not None:
        return cast(Path, args.manifest)
    return _default_repo_root() / "data" / "providers" / provider_id / "source-manifest.json"


def _discovery_url_builders(
    client: SourceProvider, provider_id: str
) -> tuple[Callable[[int], str] | None, Callable[[str, int], str] | None]:
    year_builder = getattr(client, "build_discovery_year_url", None)
    exam_builder = getattr(client, "build_discovery_exam_url", None)
    if callable(year_builder) and callable(exam_builder):
        return cast(Callable[[int], str], year_builder), cast(
            Callable[[str, int], str], exam_builder
        )
    year_builder = getattr(client, "build_probe_year_url", None)
    exam_builder = getattr(client, "build_probe_exam_url", None)
    if callable(year_builder) and callable(exam_builder):
        return cast(Callable[[int], str], year_builder), cast(
            Callable[[str, int], str], exam_builder
        )
    if provider_id == "moex":
        return make_year_search_url, make_result_url
    return None, None


def _merge_discovery_manifest(
    manifest: SourceManifest,
    discoveries: list[tuple[int, list[ExamOption]]],
    *,
    captured_at: str,
    year_url_builder: Callable[[int], str],
    exam_url_builder: Callable[[str, int], str],
    retain_removed_exams: bool = False,
) -> SourceManifest:
    manifest.probe_policy["discovery_mode"] = "official-year-exam-listing"
    manifest.probe_policy["last_discovery_at"] = captured_at
    for year_ad, exams in discoveries:
        year_key = str(year_ad)
        current_codes = [exam.code for exam in exams]
        existing_year = dict(manifest.years.get(year_key, {}))
        previous_codes = set(existing_year.get("exam_codes", []))
        existing_year.update(
            {
                "year_ad": year_ad,
                "year_roc": year_ad - 1911,
                "search_url": year_url_builder(year_ad),
                "exam_codes": current_codes,
                "exam_codes_hash": hash_exam_codes(current_codes),
                "discovered_at": captured_at,
            }
        )
        manifest.years[year_key] = existing_year
        removed_codes = previous_codes - set(current_codes)
        removed_exams = {
            code: manifest.exams[code] for code in removed_codes if code in manifest.exams
        }
        for removed_code in removed_codes:
            manifest.exams.pop(removed_code, None)
        for exam in exams:
            existing_exam = dict(manifest.exams.get(exam.code, {}))
            existing_exam.update(
                {
                    "source_exam_id": exam.code,
                    "year_ad": exam.year_ad,
                    "year_roc": exam.year_roc,
                    "result_url": exam_url_builder(exam.code, exam.year_ad),
                    "exam_label": exam.label,
                    "discovered_at": captured_at,
                }
            )
            manifest.exams[exam.code] = existing_exam
        retained_codes = set(manifest.probe_policy.get("retained_exam_codes", []))
        if retain_removed_exams:
            # Full and incremental syncs deliberately retain an event that the
            # source stops listing. Keep the same event in the manifest's exam
            # ledger while ``years[].exam_codes`` remains the current source
            # snapshot; otherwise the next successful sync makes the strict
            # source-inventory gate reject the retained provider state.
            manifest.exams.update(removed_exams)
            retained_codes.update(removed_exams)
        retained_codes.difference_update(current_codes)
        if retained_codes:
            manifest.probe_policy["retained_exam_codes"] = sorted(retained_codes)
        else:
            manifest.probe_policy.pop("retained_exam_codes", None)
    return manifest


def _discovery_coverage(manifest: SourceManifest) -> dict[str, list[str]]:
    return {year: sorted(entry.get("exam_codes", [])) for year, entry in manifest.years.items()}


def _refresh_manifest_from_sync(
    args: argparse.Namespace,
    provider: SourceProvider,
    provider_id: str,
    discoveries: list[tuple[int, list[ExamOption]]],
) -> SourceManifest | None:
    """Record the events this sync discovered in the provider's own manifest.

    The deploy gate requires source-manifest.json to cover every local event, but
    nothing in the automation ever refreshed it: discover.yml is dispatch-only
    and does not even pass --write-manifest. So the first newly announced exam
    year for any provider jammed publication until a human regenerated the
    snapshot - special_admission discovered ROC 116 on 2026-08-08 and deploys
    stayed red for a day.

    The existing --write-manifest flag cannot do this. It goes through
    probe_latest, which returns 1 for a provider with no probe URL model -
    special_admission among them - and it is gated on the sync having no
    failures at all.

    Returns the manifest only when discovered coverage actually changed, so an
    ordinary sync that finds nothing new leaves no diff behind, and None when
    the provider cannot enumerate its own source. Those providers already carry
    reviewed, non-enforced manifest gaps; failing their sync over it would be a
    regression, not a fix.
    """
    if not discoveries:
        return None
    year_url_builder, exam_url_builder = _discovery_url_builders(provider, provider_id)
    if year_url_builder is None or exam_url_builder is None:
        return None
    manifest = load_source_manifest(
        _resolve_sync_manifest_path(args, provider_id), provider_id=provider_id
    )
    before = _discovery_coverage(manifest)
    _merge_discovery_manifest(
        manifest,
        discoveries,
        captured_at=datetime.now().astimezone().isoformat(),
        year_url_builder=year_url_builder,
        exam_url_builder=exam_url_builder,
        retain_removed_exams=True,
    )
    if _discovery_coverage(manifest) == before:
        return None
    return manifest


def command_discover(args: argparse.Namespace, client: SourceProvider | None = None) -> int:
    client = _provider_for_args(args, client)
    provider_id = _provider_id_for_args(args, client)
    write_manifest = bool(getattr(args, "write_manifest", False))
    manifest = None
    if write_manifest:
        year_url_builder, exam_url_builder = _discovery_url_builders(client, provider_id)
        if year_url_builder is None or exam_url_builder is None:
            print(
                (
                    f"--write-manifest is not supported for provider "
                    f"{provider_id}: missing source URL model"
                ),
                flush=True,
            )
            return 1
        manifest_path = _resolve_discovery_manifest_path(args, provider_id)
        manifest = load_source_manifest(manifest_path, provider_id=provider_id)
    else:
        year_url_builder = exam_url_builder = None

    years = _discover_years(client, args.years)
    payload = []
    discoveries = []
    delay_seconds = float(getattr(args, "delay_seconds", 0.0))
    if delay_seconds < 0:
        print("--delay-seconds must not be negative", flush=True)
        return 1
    for index, year in enumerate(years):
        if index and delay_seconds:
            time.sleep(delay_seconds)
        exams = retry_network(partial(client.discover_exams, year))
        discoveries.append((year, exams))
        payload.append(
            {
                "year_ad": year,
                "year_roc": year - 1911,
                "exams": [exam.__dict__ for exam in exams],
            }
        )
    if manifest is not None:
        assert year_url_builder is not None and exam_url_builder is not None
        _merge_discovery_manifest(
            manifest,
            discoveries,
            captured_at=datetime.now().astimezone().isoformat(),
            year_url_builder=year_url_builder,
            exam_url_builder=exam_url_builder,
        )
        write_source_manifest(manifest_path, manifest)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def command_build_bundles(args: argparse.Namespace) -> int:
    print("Loading existing data...", flush=True)
    existing_raw_pages, existing_catalog, _, existing_failures = load_existing_state(args.data_dir)
    aliases = load_alias_rules(args.aliases)
    existing_catalog = renormalize_catalog(existing_catalog, aliases)
    groups = len({p.canonical_id for p in existing_catalog.papers})
    print(f"Found {len(existing_catalog.papers)} papers in {groups} exam groups", flush=True)
    rebuild_result = build_bundles(
        bundle_dir=args.bundle_dir,
        mirror_dir=args.mirror_dir,
        normalized=existing_catalog,
        bundle_base_url=args.bundle_base_url,
        on_progress=lambda i, total, name, count: print(
            f"  Building [{i}/{total}] {name} ({count} files)", flush=True
        ),
        on_load_progress=lambda i, total: print(
            f"  Scanning existing bundles... {i}/{total}", flush=True
        ),
        min_years=args.min_years,
    )
    bundles = rebuild_result.bundles
    failures = existing_failures + rebuild_result.failures
    write_data_files(
        args.data_dir, existing_raw_pages, existing_catalog, aliases, bundles, failures
    )
    print(
        f"Built {len(bundles)} bundles, {len(rebuild_result.failures)} bundle failures", flush=True
    )
    if failures:
        print(f"{len(failures)} total failures (see data/sync-failures.json)", flush=True)
        return 1
    return 0


def run_probe_latest(
    args: argparse.Namespace, client: SourceProvider | None = None, now: str | None = None
) -> int:
    probe_client = _provider_for_args(args, client)
    generated_at = now or datetime.now().astimezone().isoformat()
    provider_id = _provider_id_for_args(args, probe_client)
    if not _supports_probe_manifest(provider_id, probe_client):
        print(
            f"probe-latest is not supported for provider {provider_id}: missing probe URL model",
            flush=True,
        )
        return 1
    manifest_path = _resolve_probe_manifest_path(args, provider_id)
    manifest = load_source_manifest(manifest_path, provider_id=provider_id)
    result = probe_latest(
        client=probe_client, manifest=manifest, year_window=args.years, now=generated_at
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result.to_output_data(), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if args.write_manifest:
        write_source_manifest(manifest_path, result.updated_manifest)
    return 0


_RELEASE_TAG_FALLBACK_HELP = (
    "Release tag to pull a preserved bundle from when the bundle record itself "
    "carries none. Bundles have owned their tag since the v2 sharding, so this "
    "is a fallback only; leaving it empty rebuilds such a bundle from the mirror."
)


def _download_release_asset(release_tag: str, asset_names: list[str], bundle_dir: Path) -> None:
    """Download the first of ``asset_names`` that the release serves.

    GitHub's asset API answers an occasional HTTP 500 (two audit-recent runs
    on 2026-11-09), so the names get three rounds before the error stands.
    """
    last_error: subprocess.CalledProcessError | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(10 * attempt)
        for asset_name in asset_names:
            try:
                subprocess.run(
                    [
                        "gh",
                        "release",
                        "download",
                        release_tag,
                        "--pattern",
                        asset_name,
                        "--dir",
                        str(bundle_dir),
                        "--clobber",
                    ],
                    check=True,
                )
                return
            except subprocess.CalledProcessError as exc:
                last_error = exc
    if last_error is not None:
        raise last_error


def _download_affected_bundles(
    bundle_dir: Path,
    existing_bundles: list[BundleAsset],
    affected_canonical_ids: set[str],
    release_tag: str,
) -> None:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    for bundle in existing_bundles:
        bundle_keys = {bundle.bundle_id, bundle.canonical_id, *bundle.legacy_canonical_ids}
        if not bundle_keys.intersection(affected_canonical_ids):
            continue
        resolved_release_tag = bundle.release_tag or release_tag
        if not resolved_release_tag:
            continue
        candidate_names = [
            asset_name
            for asset_name in dict.fromkeys([bundle.asset_name, *bundle.legacy_asset_names])
            if asset_name
        ]
        if not candidate_names:
            continue
        if any((bundle_dir / asset_name).exists() for asset_name in candidate_names):
            continue
        _download_release_asset(resolved_release_tag, candidate_names, bundle_dir)


def _restore_new_public_bundle_files(
    args: argparse.Namespace,
    client: SourceProvider,
    catalog: NormalizedCatalog,
    existing_bundles: list[BundleAsset],
    affected_ids: set[str],
) -> list[SyncFailure]:
    # A bundle crossing the site's year threshold has no previous release ZIP.
    # Its retained years still need bytes on a runner with an empty mirror.
    config = get_site_config(args.site_id)
    eligible_ids = public_bundle_ids(
        catalog,
        min_years=config.public_min_years,
        min_years_by_canonical_prefix=config.public_min_years_by_canonical_prefix,
    )
    published_ids = {bundle.bundle_id or bundle.canonical_id for bundle in existing_bundles}
    new_public_ids = (eligible_ids - published_ids) & affected_ids
    papers = [
        paper
        for paper in catalog.papers
        if (paper.bundle_id or paper.canonical_id) in new_public_ids
    ]
    return restore_catalog_files(
        client,
        MirrorStore(args.mirror_dir),
        NormalizedCatalog(papers=papers, review_queue=[]),
    )


def _write_probe_manifest_if_present(probe: dict[str, Any], manifest_path: Path) -> None:
    updated_manifest = probe.get("updated_manifest")
    if isinstance(updated_manifest, dict):
        write_source_manifest(manifest_path, source_manifest_from_data(updated_manifest))


def _repo_root_from_data_dir(data_dir: Path) -> Path:
    return data_dir.parent


def _resolve_sync_bundle_dir(args: argparse.Namespace) -> Path:
    bundle_dir = getattr(args, "bundle_dir", None)
    if bundle_dir is not None:
        return cast(Path, bundle_dir)
    return site_paths(_repo_root_from_data_dir(args.data_dir), args.site_id).bundle_dir


def _write_publish_plan(
    path: Path,
    *,
    site_id: str,
    affected_canonical_ids: set[str],
    canonical_aliases: dict[str, list[str]],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "site_id": site_id,
        "affected_canonical_ids": sorted(affected_canonical_ids),
        "canonical_aliases": {
            canonical_id: sorted(alias_ids)
            for canonical_id, alias_ids in sorted(canonical_aliases.items())
        },
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _load_publish_plan(
    path: Path | None, site_id: str
) -> tuple[set[str] | None, dict[str, list[str]]]:
    if path is None:
        return None, {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload_site_id = str(payload.get("site_id") or site_id)
    if payload_site_id != site_id:
        raise ValueError(
            f"Publish plan site_id mismatch: expected {site_id}, got {payload_site_id}"
        )
    affected = {
        str(canonical_id)
        for canonical_id in payload.get("affected_canonical_ids", [])
        if canonical_id
    }
    raw_aliases = payload.get("canonical_aliases", {})
    canonical_aliases = (
        {
            str(canonical_id): [str(alias_id) for alias_id in alias_ids if alias_id]
            for canonical_id, alias_ids in raw_aliases.items()
            if alias_ids
        }
        if isinstance(raw_aliases, dict)
        else {}
    )
    return affected, canonical_aliases


def _print_failures(failures: list[SyncFailure]) -> None:
    for failure in failures:
        parts = [failure.stage, failure.source_exam_id]
        if failure.paper_code:
            parts.append(failure.paper_code)
        if failure.file_type:
            parts.append(failure.file_type)
        detail = " ".join(parts)
        print(f"{detail}: {failure.message}")
        if failure.url:
            print(f"  url: {failure.url}")


def run_sync_targeted(args: argparse.Namespace, client: SourceProvider | None = None) -> int:
    probe = json.loads(args.probe.read_text(encoding="utf-8"))
    if not probe.get("should_sync", False):
        return 0

    try:
        sync_client, provider_id = _provider_for_targeted_probe(args, probe, client)
    except ValueError as exc:
        print(str(exc), flush=True)
        return 1
    removed_exam_ids = set(probe.get("removed_exam_codes", []))
    try:
        exam_codes = _targeted_exam_codes_from_probe(probe, provider_id)
    except ValueError as exc:
        print(str(exc), flush=True)
        return 1
    aliases = load_alias_rules(args.aliases)
    provider_state = _provider_state_paths(args.data_dir, args.mirror_dir, provider_id)
    existing_provider_raw_pages, existing_provider_catalog, existing_provider_failures = (
        load_provider_state(provider_state)
    )
    refreshed_raw_pages, refreshed_catalog, sync_failures = sync_exam_pages(
        client=sync_client,
        exam_codes=exam_codes,
        mirror_store=MirrorStore(args.mirror_dir),
        alias_rules=aliases,
        mirror_base_url="",
        download_attachments=args.download_attachments,
        refresh_files=bool(getattr(args, "refresh_files", False)),
        previous_pages=existing_provider_raw_pages,
    )
    allow_partial = bool(getattr(args, "allow_partial", False))
    # Targeted sync remains fail-closed by default.  The explicit partial mode
    # is for source pages where some files are valid and others are proven
    # unavailable; it writes the valid subset and retains every failure.
    if sync_failures and not allow_partial:
        _print_failures(sync_failures)
        return 1
    refreshed_exam_ids = {page.source_exam_id for page in refreshed_raw_pages}
    provider_raw_pages, provider_normalized, _, affected_canonical_ids, canonical_aliases = (
        merge_targeted_state(
            existing_raw_pages=existing_provider_raw_pages,
            existing_catalog=existing_provider_catalog,
            existing_bundles=[],
            refreshed_raw_pages=refreshed_raw_pages,
            refreshed_catalog=refreshed_catalog,
            removed_exam_ids=removed_exam_ids,
        )
    )
    if getattr(args, "download_affected_bundles", False) and affected_canonical_ids:
        site = site_paths(_repo_root_from_data_dir(args.data_dir), args.site_id)
        existing_bundles = load_site_bundles(site)
        _download_affected_bundles(
            _resolve_sync_bundle_dir(args),
            existing_bundles,
            affected_canonical_ids,
            args.release_tag,
        )
        restoration_failures = _restore_new_public_bundle_files(
            args,
            sync_client,
            provider_normalized,
            existing_bundles,
            affected_canonical_ids,
        )
        if restoration_failures:
            _print_failures(restoration_failures)
            return 1
    if args.publish_plan_output is not None:
        _write_publish_plan(
            args.publish_plan_output,
            site_id=args.site_id,
            affected_canonical_ids=affected_canonical_ids,
            canonical_aliases=canonical_aliases,
        )
    replaced_exam_ids = refreshed_exam_ids | removed_exam_ids
    provider_failures = [
        failure
        for failure in existing_provider_failures
        if failure.source_exam_id not in replaced_exam_ids
    ]
    provider_failures.extend(sync_failures)
    write_provider_state(
        provider_state,
        raw_pages=provider_raw_pages,
        normalized=provider_normalized,
        aliases=aliases,
        failures=provider_failures,
        manifest=_provider_manifest_from_probe(probe),
    )
    record_successful_sync(provider_state, refreshed_raw_pages, sync_failures)
    _write_probe_manifest_if_present(probe, _resolve_sync_manifest_path(args, provider_id))
    if sync_failures:
        _print_failures(sync_failures)
        if allow_partial:
            print(
                "Committed partial targeted state; successful files were retained and "
                "source failures remain recorded for follow-up.",
                flush=True,
            )
        return 1
    return 0


def command_repair_failures(args: argparse.Namespace, client: SourceProvider | None = None) -> int:
    repair_client = _provider_for_args(args, client)
    provider_id = _provider_id_for_args(args, repair_client)
    provider_state = _provider_state_paths(args.data_dir, args.mirror_dir, provider_id)
    existing_raw_pages, existing_catalog, existing_failures = load_provider_state(provider_state)
    requested_years = set(args.years or [])
    requested_exam_ids = set(args.source_exam_id or [])
    repair_stages = set(args.stages)
    selected_failures = [
        failure
        for failure in existing_failures
        if failure.stage in repair_stages
        and (not requested_years or failure.year_roc + 1911 in requested_years)
        and (not requested_exam_ids or failure.source_exam_id in requested_exam_ids)
    ]
    if not selected_failures:
        print(f"No matching repairable failures for provider {provider_id}.", flush=True)
        return 0

    exam_codes = sorted(
        {(failure.source_exam_id, failure.year_roc + 1911) for failure in selected_failures}
    )
    print(f"Repairing {len(exam_codes)} failed source exam(s) for {provider_id}...", flush=True)
    aliases = load_alias_rules(args.aliases)
    refreshed_raw_pages, refreshed_catalog, sync_failures = sync_exam_pages(
        client=repair_client,
        exam_codes=exam_codes,
        mirror_store=MirrorStore(args.mirror_dir),
        alias_rules=aliases,
        mirror_base_url="",
        download_attachments=not args.skip_attachments,
        refresh_files=bool(getattr(args, "refresh_files", False)),
        previous_pages=existing_raw_pages,
    )
    failed_exam_ids = {failure.source_exam_id for failure in sync_failures}
    safe_exam_ids = {
        page.source_exam_id
        for page in refreshed_raw_pages
        if page.source_exam_id not in failed_exam_ids
    }
    safe_raw_pages = [page for page in refreshed_raw_pages if page.source_exam_id in safe_exam_ids]
    safe_catalog = NormalizedCatalog(
        papers=[
            paper for paper in refreshed_catalog.papers if paper.source_exam_id in safe_exam_ids
        ],
        review_queue=[
            item for item in refreshed_catalog.review_queue if item.source_exam_id in safe_exam_ids
        ],
    )
    merged_raw_pages, merged_catalog, _, _affected_canonical_ids, _canonical_aliases = (
        merge_incremental_state(
            existing_raw_pages=existing_raw_pages,
            existing_catalog=existing_catalog,
            existing_bundles=[],
            refreshed_raw_pages=safe_raw_pages,
            refreshed_catalog=safe_catalog,
        )
    )
    provider_failures = [
        failure for failure in existing_failures if failure.source_exam_id not in safe_exam_ids
    ]
    provider_failures.extend(sync_failures)
    write_provider_state(
        provider_state,
        raw_pages=merged_raw_pages,
        normalized=merged_catalog,
        aliases=aliases,
        failures=provider_failures,
        manifest=None,
    )
    record_successful_sync(provider_state, refreshed_raw_pages, sync_failures)
    selected_keys = {(failure.source_exam_id, failure.year_roc) for failure in selected_failures}
    remaining = [
        failure
        for failure in provider_failures
        if (failure.source_exam_id, failure.year_roc) in selected_keys
    ]
    print(
        f"Repaired {len(safe_exam_ids)}/{len(exam_codes)} source exam(s); "
        f"{len(remaining)} related failure(s) remain.",
        flush=True,
    )
    if sync_failures:
        _print_failures(sync_failures)
    return 1 if remaining else 0


def command_sync(args: argparse.Namespace, client: SourceProvider | None = None) -> int:
    provider = _provider_for_args(args, client)
    provider_id = _provider_id_for_args(args, provider)
    provider_state = _provider_state_paths(args.data_dir, args.mirror_dir, provider_id)
    if args.publish_plan_output is not None:
        args.publish_plan_output.unlink(missing_ok=True)
    if getattr(args, "write_manifest", False) and not _supports_probe_manifest(
        provider_id, provider
    ):
        print(
            (
                f"--write-manifest is not supported for "
                f"provider {provider_id}: missing probe URL model"
            ),
            flush=True,
        )
        return 1
    # A changed upstream listing holds the refresh for review; earlier state is kept.
    held_discovery: list[ReviewItem] = []
    try:
        if getattr(args, "year_window", None):
            years = retry_network(lambda: _latest_years(provider, args.year_window))
        else:
            years = retry_network(lambda: _discover_years(provider, args.years))
    except UnreviewedSourceFile as held:
        print(f"Provider {provider_id} discovery held for review: {held}", flush=True)
        years = []
        held_discovery.append(held.review_item(provider_id, event_id=f"{provider_id}-discovery"))
    except Exception as exc:
        existing_provider_raw_pages, existing_provider_catalog, _existing_provider_failures = (
            load_provider_state(provider_state)
        )
        if existing_provider_raw_pages or existing_provider_catalog.papers:
            print(
                (
                    f"Provider {provider_id} discovery unavailable "
                    f"({exc}); preserving existing provider state."
                ),
                flush=True,
            )
            return 1
        print(
            (
                f"Provider {provider_id} discovery failed and "
                f"no existing provider state is available: {exc}"
            ),
            flush=True,
        )
        return 1
    aliases = load_alias_rules(args.aliases)
    mirror_store = MirrorStore(args.mirror_dir)
    existing_provider_raw_pages, existing_provider_catalog, existing_provider_failures = (
        load_provider_state(provider_state)
    )
    all_raw_pages: list[SourceExamPage] = []
    all_papers: list[NormalizedPaper] = []
    all_review_queue: list[ReviewItem] = list(held_discovery)
    all_sync_failures: list[SyncFailure] = []

    discoveries: list[tuple[int, list[ExamOption]]] = []

    for year in years:
        try:
            discovered_exams = retry_network(partial(provider.discover_exams, year))
            discoveries.append((year, discovered_exams))
            exam_codes = [(exam.code, exam.year_ad) for exam in discovered_exams]
        except UnreviewedSourceFile as held:
            print(f"Year {year}: exam discovery held for review: {held}")
            event_id = f"{provider_id}-{year}"
            all_review_queue.append(
                held.review_item(provider_id, event_id=event_id, year_roc=year - 1911)
            )
            continue
        except Exception as exc:
            print(f"Year {year}: failed to discover exams: {exc}")
            all_sync_failures.append(
                SyncFailure(
                    stage="discover",
                    source_exam_id=f"{provider_id}-{year}",
                    year_roc=year - 1911,
                    paper_code="",
                    file_type="",
                    url="",
                    message=f"Failed to discover exams: {exc}",
                )
            )
            continue
        requested_exam_ids = set(getattr(args, "source_exam_id", []) or [])
        if requested_exam_ids:
            exam_codes = [
                exam_code for exam_code in exam_codes if exam_code[0] in requested_exam_ids
            ]
        print(f"Syncing year {year} ({len(exam_codes)} exams)...")
        try:
            raw_pages_year, catalog_year, failures_year = sync_exam_pages(
                client=provider,
                exam_codes=exam_codes,
                mirror_store=mirror_store,
                alias_rules=aliases,
                mirror_base_url="",
                download_attachments=args.download_attachments,
                refresh_files=bool(getattr(args, "refresh_files", False)),
                previous_pages=existing_provider_raw_pages,
            )
        except Exception as exc:
            print(f"Year {year}: failed with unexpected error: {exc}")
            all_sync_failures.append(
                SyncFailure(
                    stage="sync",
                    source_exam_id=f"{provider_id}-{year}",
                    year_roc=year - 1911,
                    paper_code="",
                    file_type="",
                    url="",
                    message=f"Failed to sync year: {exc}",
                )
            )
            continue
        all_raw_pages.extend(raw_pages_year)
        all_papers.extend(catalog_year.papers)
        all_review_queue.extend(catalog_year.review_queue)
        all_sync_failures.extend(failures_year)
        print(
            f"Year {year}: {len(raw_pages_year)} exams, "
            f"{len(catalog_year.papers)} papers, {len(failures_year)} failures"
        )

    refreshed_raw_pages = all_raw_pages
    refreshed_catalog = NormalizedCatalog(papers=all_papers, review_queue=all_review_queue)
    sync_failures = all_sync_failures

    incremental_mode = getattr(args, "year_window", None) is not None
    if incremental_mode:
        failed_exam_ids = {failure.source_exam_id for failure in sync_failures}
        safe_raw_pages = [
            page for page in refreshed_raw_pages if page.source_exam_id not in failed_exam_ids
        ]
        safe_catalog = NormalizedCatalog(
            papers=[p for p in refreshed_catalog.papers if p.source_exam_id not in failed_exam_ids],
            review_queue=[
                r for r in refreshed_catalog.review_queue if r.source_exam_id not in failed_exam_ids
            ],
        )
        provider_raw_pages, provider_normalized, _, affected_canonical_ids, canonical_aliases = (
            merge_incremental_state(
                existing_raw_pages=existing_provider_raw_pages,
                existing_catalog=existing_provider_catalog,
                existing_bundles=[],
                refreshed_raw_pages=safe_raw_pages,
                refreshed_catalog=safe_catalog,
            )
        )
        refreshed_exam_ids = {page.source_exam_id for page in refreshed_raw_pages}
        provider_failures = [
            failure
            for failure in existing_provider_failures
            if failure.source_exam_id not in refreshed_exam_ids
        ]
        provider_failures.extend(sync_failures)
        # Retained failures are kept on record but must not fail this run. They
        # belong to events outside the year window, so this run never re-fetched
        # them and has learned nothing new about them - the same reasoning the
        # full-sync branch below states, and what sync-targeted already does.
        # Counting them made audit-recent permanently red: MOEX has served an
        # HTML placeholder for five ROC 85/90/93 files since before any of this
        # automation existed, so a two-year audit that fetched 9,323 papers with
        # zero failures still exited 1 and published nothing.
        failures = sync_failures
    else:
        # A full sync used to overwrite provider state with whatever the source
        # served that run, so an event the source stopped listing was deleted
        # along with every paper under it - silently, because a source that no
        # longer offers a page reports no failure. Merging on source_exam_id
        # replaces only what this run actually saw and retains the rest, which
        # is what an archive of past papers has to do. It also keeps the
        # retained papers referenced, so --prune-orphaned-mirror leaves their
        # mirrored files alone.
        provider_raw_pages, provider_normalized, _, affected_canonical_ids, canonical_aliases = (
            merge_incremental_state(
                existing_raw_pages=existing_provider_raw_pages,
                existing_catalog=existing_provider_catalog,
                existing_bundles=[],
                refreshed_raw_pages=refreshed_raw_pages,
                refreshed_catalog=refreshed_catalog,
            )
        )
        # Keep the failure evidence for events this run never fetched, just
        # as the incremental branch does. Successful refreshes replace old
        # failures, while the run's exit status still reflects only new ones.
        refreshed_exam_ids = {page.source_exam_id for page in refreshed_raw_pages}
        provider_failures = [
            failure
            for failure in existing_provider_failures
            if failure.source_exam_id not in refreshed_exam_ids
        ]
        provider_failures.extend(sync_failures)
        failures = sync_failures
    # A failure matching an exact reviewed coverage exception stays in the ledger
    # but no longer fails the run, as publication validation and the history
    # audit already treat it. GEPT still lists two superior PDFs it has answered
    # with HTTP 404 since 2026-10-20, so every certification sync went red.
    exceptions = load_coverage_exceptions(_repo_root_from_data_dir(args.data_dir), provider_id)
    failures = [
        failure
        for failure in failures
        if failure_exception_for(provider_id, failure, exceptions) is None
    ]
    if len(failures) < len(sync_failures):
        print(
            f"{len(sync_failures) - len(failures)} failure(s) match reviewed coverage "
            "exceptions and stay recorded.",
            flush=True,
        )
    # Discovery that succeeded this run resolves its earlier hold.
    resolved = {f"{provider_id}-{year}" for year, _ in discoveries}
    if not held_discovery:
        resolved.add(f"{provider_id}-discovery")
    provider_normalized.review_queue = [
        item
        for item in provider_normalized.review_queue
        if item.source_exam_id not in resolved
        or not item.classification_signature.startswith(HELD_SOURCE_FILE_SIGNATURES)
    ]
    download_bundles = getattr(args, "download_affected_bundles", False)
    restore_new_files = getattr(args, "restore_new_public_files", False)
    if (download_bundles or restore_new_files) and affected_canonical_ids:
        site = site_paths(_repo_root_from_data_dir(args.data_dir), args.site_id)
        existing_bundles = load_site_bundles(site)
        if download_bundles:
            _download_affected_bundles(
                _resolve_sync_bundle_dir(args),
                existing_bundles,
                affected_canonical_ids,
                args.release_tag,
            )
        restoration_failures = _restore_new_public_bundle_files(
            args,
            provider,
            provider_normalized,
            existing_bundles,
            affected_canonical_ids,
        )
        if restoration_failures:
            _print_failures(restoration_failures)
            return 1
    if args.publish_plan_output is not None:
        _write_publish_plan(
            args.publish_plan_output,
            site_id=args.site_id,
            affected_canonical_ids=affected_canonical_ids,
            canonical_aliases=canonical_aliases,
        )
    provider_manifest = None
    manifest_output = None
    if getattr(args, "write_manifest", False) and not failures:
        manifest_output = _resolve_sync_manifest_path(args, provider_id)
        manifest = load_source_manifest(manifest_output, provider_id=provider_id)
        result = probe_latest(
            client=provider,
            manifest=manifest,
            year_window=len(years),
            now=datetime.now().astimezone().isoformat(),
        )
        provider_manifest = result.updated_manifest
    if provider_manifest is None:
        # Keep the discovery snapshot in step with the events this sync just
        # persisted, in the same commit, so a newly announced exam year cannot
        # block the deploy gate. write_provider_state does the writing.
        provider_manifest = _refresh_manifest_from_sync(args, provider, provider_id, discoveries)
    refresh_source_manifest = getattr(provider, "refresh_source_manifest", None)
    if not failures and callable(refresh_source_manifest):
        current_manifest = provider_manifest or load_source_manifest(
            provider_state.source_manifest_path, provider_id=provider_id
        )
        provider_manifest = refresh_source_manifest(
            current_manifest,
            provider_raw_pages,
            args.mirror_dir,
            datetime.now().astimezone().isoformat(),
        )
    write_provider_state(
        provider_state,
        raw_pages=provider_raw_pages,
        normalized=provider_normalized,
        aliases=aliases,
        failures=provider_failures,
        manifest=provider_manifest,
    )
    # A rejected provider write must not advance an explicitly requested
    # manifest either. The scoped writer already saves its owning manifest.
    if manifest_output is not None and manifest_output != provider_state.source_manifest_path:
        assert provider_manifest is not None
        write_source_manifest(manifest_output, provider_manifest)
    record_successful_sync(provider_state, refreshed_raw_pages, sync_failures)
    if failures:
        _print_failures(failures)
        print(
            f"Completed with {len(failures)} failure(s). See data/sync-failures.json for details."
        )
        return 1
    if getattr(args, "prune_orphaned_mirror", False):
        try:
            prune_result = mirror_store.prune_unreferenced_provider(
                provider_id,
                provider_raw_pages,
                provider_normalized,
                apply=True,
            )
        except ValueError as exc:
            print(str(exc), flush=True)
            return 1
        print(
            f"Pruned {prune_result.removed_files} unreferenced mirror file(s) for {provider_id}; "
            f"reclaimed {prune_result.reclaimable_bytes} bytes.",
            flush=True,
        )
        if prune_result.preserved_unique_files:
            print(
                f"Preserved {prune_result.preserved_unique_files} unique unreferenced payload(s).",
                flush=True,
            )
    return 0


def command_dedupe_mirror(args: argparse.Namespace) -> int:
    result = MirrorStore(args.mirror_dir).deduplicate_existing(apply=args.apply)
    action = "Deduplicated" if args.apply else "Would deduplicate"
    print(
        f"{action} {result.relinked_files} file(s) across "
        f"{result.duplicate_groups} duplicate payload group(s); "
        f"reclaimable {result.reclaimable_bytes} bytes "
        f"from {result.scanned_files} scanned file(s).",
        flush=True,
    )
    return 0


def command_prune_orphaned_mirror(args: argparse.Namespace) -> int:
    provider_state = _provider_state_paths(args.data_dir, args.mirror_dir, args.provider)
    raw_pages, catalog, _failures = load_provider_state(provider_state)
    try:
        result = MirrorStore(args.mirror_dir).prune_unreferenced_provider(
            args.provider,
            raw_pages,
            catalog,
            apply=args.apply,
            duplicates_only=args.duplicates_only,
        )
    except ValueError as exc:
        print(str(exc), flush=True)
        return 1
    action = "Pruned" if args.apply else "Would prune"
    print(
        f"{action} {result.removed_files} unreferenced mirror file(s) for {args.provider}; "
        f"reclaimable {result.reclaimable_bytes} bytes "
        f"from {result.scanned_files} scanned file(s).",
        flush=True,
    )
    if args.duplicates_only:
        print(
            f"Preserved {result.preserved_unique_files} unique unreferenced payload(s).", flush=True
        )
    return 0


def command_plan_release(args: argparse.Namespace) -> int:
    try:
        plan = build_release_plan(
            args.repo_root, site_id=args.site_id, release_tag_prefix=args.release_tag_prefix
        )
        write_release_plan(plan, args.output)
    except ValueError as exc:
        print(str(exc), flush=True)
        return 1
    print(
        f"Planned {len(plan['bundles'])} bundles across {len(plan['shards'])} release shards; "
        f"report: {args.output}",
        flush=True,
    )
    return 0


def command_audit_history(args: argparse.Namespace) -> int:
    check_mirror = not args.skip_mirror_check
    if check_mirror and not (args.repo_root / "mirror").exists():
        # Fail loudly rather than reporting every retained paper as a download
        # gap.  The mirror is gitignored operational state, so a checkout
        # without it must opt out explicitly instead of silently producing a
        # report that looks like catastrophic data loss.
        print(
            f"Mirror tree not found at {args.repo_root / 'mirror'}. "
            "Pass --skip-mirror-check to audit the checked-in dimensions only.",
            flush=True,
        )
        return 1
    report = build_history_coverage_audit(
        args.repo_root,
        site_id=args.site_id,
        provider_ids=args.provider,
        probe_sources=args.probe_sources,
        check_mirror=check_mirror,
    )
    write_history_coverage_audit(report, args.output)
    scope = "" if check_mirror else " (mirror check skipped)"
    print(
        f"Audited {report['provider_count']} provider(s); "
        f"{report['summary'].get('parser_gap', 0)} "
        f"source-only event(s){scope}. Report: {args.output}",
        flush=True,
    )
    return history_audit_exit_code(report, strict=args.strict)


def command_repair_mirror_collisions(args: argparse.Namespace) -> int:
    report = repair_mirror_collisions(args.repo_root, site_id=args.site_id, apply=args.apply)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(f"Mirror collision report: {args.output}; {len(report['errors'])} errors", flush=True)
    return 1 if report["errors"] else 0


def command_audit_files(args: argparse.Namespace) -> int:
    if args.release_tag is not None and (args.prune_redundant or args.isolate_unreferenced):
        print("--release-tag audits one shard and cannot clean up local archives", flush=True)
        return 2
    try:
        report = audit_site_archives(
            args.repo_root,
            site_id=args.site_id,
            verify_content=args.verify_content or args.prune_redundant or args.isolate_unreferenced,
            release_tag=args.release_tag,
        )
    except ValueError as exc:
        print(str(exc), flush=True)
        return 1
    if args.prune_redundant and not report["errors"]:
        prune_redundant_archives(args.repo_root, site_id=args.site_id, report=report)
    if args.isolate_unreferenced and not report["errors"]:
        isolate_unreferenced_archives(args.repo_root, site_id=args.site_id, report=report)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(
        f"Audited {report['archive_count']} archives; {len(report['errors'])} errors; "
        f"{len(report['unreferenced_archives'])} unreferenced archives. Report: {args.output}",
        flush=True,
    )
    return 1 if report["errors"] else 0


def command_audit_catalog(args: argparse.Namespace) -> int:
    report = build_catalog_audit(
        args.repo_root, site_id=args.site_id, include_publication_backlog=True
    )
    write_catalog_audit(report, args.output)
    print(
        f"Scanned {report['paper_records_scanned']} records "
        f"across {report['provider_count']} providers; "
        f"{len(report['mixed_legacy_groups'])} legacy groups require split and "
        f"{report['records_needing_review']} records require review. Report: {args.output}",
        flush=True,
    )
    # planned_bundle_count covers every registered provider from raw records;
    # current_bundle_count covers only what the public projection published.
    # Quarantined providers are withheld from that projection deliberately, so
    # the two differ by design and subtracting them measures nothing. Use the
    # backlog check, which reads the same population publish-site does.
    backlog = report["publication_backlog"]
    if backlog["unpublished_bundle_count"]:
        print(
            f"WARNING: {backlog['unpublished_bundle_count']} publishable bundle(s) covering "
            f"{backlog['unpublished_record_count']} paper "
            f"record(s) are absent from the published site: "
            + ", ".join(f"{p} {n}" for p, n in backlog["unpublished_by_provider"].items()),
            flush=True,
        )
    return audit_exit_code(report, strict=args.strict)


def command_migrate_catalog(args: argparse.Namespace) -> int:
    site_config = get_site_config(args.site_id)
    provider_ids = (args.provider,) if args.provider else site_config.provider_ids
    migrated = 0
    records = 0
    for provider_id in provider_ids:
        provider = provider_paths(args.repo_root, provider_id)
        if not provider.data_dir.exists():
            continue
        raw_pages, catalog, failures = load_provider_state(provider)
        aliases = load_alias_rules(provider.aliases_path)
        migrated_catalog = renormalize_catalog(catalog, aliases)
        manifest = None
        if provider.source_manifest_path.exists():
            manifest = load_source_manifest(provider.source_manifest_path, provider_id=provider_id)
        write_provider_state(
            provider,
            raw_pages=raw_pages,
            normalized=migrated_catalog,
            aliases=aliases,
            failures=failures,
            manifest=manifest,
        )
        migrated += 1
        records += len(migrated_catalog.papers)
    print(
        f"Migrated {records} paper records across {migrated} providers to exam-identity-v2",
        flush=True,
    )
    return 0


def command_publish_site(args: argparse.Namespace) -> int:
    try:
        affected_canonical_ids, canonical_aliases = _load_publish_plan(
            args.publish_plan, args.site_id
        )
        if getattr(args, "download_affected_bundles", False):
            site = site_paths(args.repo_root, args.site_id)
            existing_bundles = load_site_bundles(site)
            affected_ids = affected_canonical_ids
            if affected_ids is None:
                affected_ids = {
                    bundle.bundle_id or bundle.canonical_id for bundle in existing_bundles
                }
            _download_affected_bundles(site.bundle_dir, existing_bundles, affected_ids, "")
        publish_site(
            args.repo_root,
            site_id=args.site_id,
            repository=args.repository,
            affected_canonical_ids=affected_canonical_ids,
            canonical_aliases=canonical_aliases,
            retain_existing_download_ids=set(getattr(args, "retain_existing_download", []) or []),
        )
    except ValueError as exc:
        print(str(exc), flush=True)
        return 1
    return 0


def command_review_queue(args: argparse.Namespace) -> int:
    try:
        get_provider(args.provider)
        provider = provider_paths(args.repo_root, args.provider)
        payload = (
            json.loads(provider.review_queue_path.read_text(encoding="utf-8"))
            if provider.review_queue_path.exists()
            else []
        )
        reviews = decode_review_queue(payload, provider.provider_id)
        rendered = json.dumps(to_plain_data(reviews), ensure_ascii=False, indent=2) + "\n"
        if args.output is None:
            print(rendered, end="")
        else:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(rendered, encoding="utf-8")
    except (ValueError, OSError) as exc:
        print(str(exc), flush=True)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app")
    subparsers = parser.add_subparsers(dest="command", required=True)
    repo_root = _default_repo_root()

    discover = subparsers.add_parser("discover", help="Discover available exams grouped by year.")
    discover.add_argument("--provider", default="moex")
    discover.add_argument("--years", nargs="*", type=int, default=None)
    discover.add_argument("--manifest", type=Path, default=None)
    discover.add_argument("--write-manifest", action="store_true")
    discover.add_argument("--delay-seconds", type=float, default=0.0)
    discover.set_defaults(handler=command_discover)

    probe_parser = subparsers.add_parser(
        "probe-latest", help="Probe recent source changes without downloading files."
    )
    probe_parser.add_argument("--provider", default="moex")
    probe_parser.add_argument("--years", type=int, default=2)
    probe_parser.add_argument("--manifest", type=Path, default=None)
    probe_parser.add_argument(
        "--output", type=Path, default=repo_root / ".tmp" / "source-probe.json"
    )
    probe_parser.add_argument("--write-manifest", action="store_true")
    probe_parser.set_defaults(handler=run_probe_latest)

    targeted = subparsers.add_parser(
        "sync-targeted", help="Sync only changed exams from a probe output file."
    )
    targeted.add_argument("--probe", type=Path, default=repo_root / ".tmp" / "source-probe.json")
    targeted.add_argument("--data-dir", type=Path, default=repo_root / "data")
    targeted.add_argument("--mirror-dir", type=Path, default=repo_root / "mirror")
    targeted.add_argument("--bundle-dir", type=Path, default=None)
    targeted.add_argument("--aliases", type=Path, default=repo_root / "data" / "aliases.json")
    targeted.add_argument("--manifest", type=Path, default=None)
    targeted.add_argument("--bundle-base-url", default="")
    targeted.add_argument("--mirror-base-url", default="")
    targeted.add_argument("--download-attachments", action="store_true", default=False)
    targeted.add_argument(
        "--refresh-files",
        action="store_true",
        help="Re-fetch files and retain superseded source bytes.",
    )
    targeted.add_argument(
        "--allow-partial",
        action="store_true",
        default=False,
        help=(
            "Write successfully mirrored records while retaining "
            "source failures; exits non-zero until they are resolved."
        ),
    )
    targeted.add_argument("--download-affected-bundles", action="store_true", default=False)
    targeted.add_argument("--publish-plan-output", type=Path, default=None)
    targeted.add_argument("--provider", default=None)
    targeted.add_argument("--site-id", default="default")
    targeted.add_argument("--release-tag", default="", help=_RELEASE_TAG_FALLBACK_HELP)
    targeted.set_defaults(handler=run_sync_targeted)

    repair = subparsers.add_parser(
        "repair-failures",
        help=(
            "Re-fetch only source exams with recorded bundle "
            "or download failures, preserving partial failures."
        ),
    )
    repair.add_argument("--provider", default="moex")
    repair.add_argument("--data-dir", type=Path, default=repo_root / "data")
    repair.add_argument("--mirror-dir", type=Path, default=repo_root / "mirror")
    repair.add_argument("--aliases", type=Path, default=repo_root / "data" / "aliases.json")
    repair.add_argument("--years", nargs="*", type=int, default=None, help="AD years to repair")
    repair.add_argument("--source-exam-id", nargs="*", default=None)
    repair.add_argument("--stages", nargs="*", default=["bundle", "download"])
    repair.add_argument("--skip-attachments", action="store_true", default=False)
    repair.add_argument(
        "--refresh-files",
        action="store_true",
        help="Re-fetch files and retain superseded source bytes.",
    )
    repair.set_defaults(handler=command_repair_failures)

    dedupe_parser = subparsers.add_parser(
        "dedupe-mirror",
        help=(
            "Replace byte-identical mirror payload copies "
            "with hard links while preserving every path."
        ),
    )
    dedupe_parser.add_argument("--mirror-dir", type=Path, default=repo_root / "mirror")
    dedupe_parser.add_argument("--apply", action="store_true", default=False)
    dedupe_parser.set_defaults(handler=command_dedupe_mirror)

    prune_parser = subparsers.add_parser(
        "prune-orphaned-mirror",
        help=(
            "Remove proven duplicate unreferenced provider files; "
            "preserves unique payloads and refuses incomplete state."
        ),
    )
    prune_parser.add_argument("--provider", required=True)
    prune_parser.add_argument("--data-dir", type=Path, default=repo_root / "data")
    prune_parser.add_argument("--mirror-dir", type=Path, default=repo_root / "mirror")
    prune_parser.add_argument("--apply", action="store_true", default=False)
    prune_mode = prune_parser.add_mutually_exclusive_group()
    prune_mode.add_argument(
        "--duplicates-only",
        action="store_true",
        default=True,
        help="Keep unique unreferenced payloads for source-history review (the default).",
    )
    prune_mode.add_argument(
        "--all-unreferenced",
        action="store_false",
        dest="duplicates_only",
        help="Include unique unreferenced payloads in explicitly reviewed cleanup.",
    )
    prune_parser.set_defaults(handler=command_prune_orphaned_mirror)

    for name in ("sync-full", "sync-incremental"):
        sync = subparsers.add_parser(name, help=f"{name} against the selected provider.")
        sync.add_argument("--data-dir", type=Path, default=repo_root / "data")
        sync.add_argument("--mirror-dir", type=Path, default=repo_root / "mirror")
        sync.add_argument("--bundle-dir", type=Path, default=None)
        sync.add_argument("--aliases", type=Path, default=repo_root / "data" / "aliases.json")
        sync.add_argument("--manifest", type=Path, default=None)
        sync.add_argument("--bundle-base-url", default="")
        sync.add_argument("--mirror-base-url", default="")
        sync.add_argument("--download-attachments", action="store_true", default=False)
        sync.add_argument(
            "--refresh-files",
            action="store_true",
            help="Re-fetch files and retain superseded source bytes.",
        )
        sync.add_argument("--download-affected-bundles", action="store_true", default=False)
        sync.add_argument(
            "--restore-new-public-files",
            action="store_true",
            default=False,
            help=(
                "Restore retained source files for newly eligible "
                "bundles without downloading release ZIPs."
            ),
        )
        sync.add_argument("--publish-plan-output", type=Path, default=None)
        sync.add_argument("--provider", default="moex")
        sync.add_argument("--site-id", default="default")
        sync.add_argument(
            "--source-exam-id",
            action="append",
            default=[],
            help="Restrict the sync to one or more source exam IDs (repeatable).",
        )
        sync.add_argument("--release-tag", default="", help=_RELEASE_TAG_FALLBACK_HELP)
        sync.add_argument("--write-manifest", action="store_true", default=False)
        sync.add_argument(
            "--prune-orphaned-mirror",
            action="store_true",
            default=False,
            help="Prune proven duplicate unreferenced files after a successful sync.",
        )
        if name == "sync-full":
            sync.add_argument("--years", nargs="*", type=int, default=None)
        else:
            sync.add_argument("--years", dest="year_window", type=int, default=3)
        sync.set_defaults(handler=command_sync)

    build_bundles_parser = subparsers.add_parser(
        "build-bundles", help="Rebuild ZIP bundles from existing local data (no network)."
    )
    build_bundles_parser.add_argument("--data-dir", type=Path, default=repo_root / "data")
    build_bundles_parser.add_argument("--mirror-dir", type=Path, default=repo_root / "mirror")
    build_bundles_parser.add_argument("--bundle-dir", type=Path, default=repo_root / "bundles")
    build_bundles_parser.add_argument(
        "--aliases", type=Path, default=repo_root / "data" / "aliases.json"
    )
    build_bundles_parser.add_argument("--bundle-base-url", default="")
    build_bundles_parser.add_argument("--min-years", type=int, default=2)
    build_bundles_parser.set_defaults(handler=command_build_bundles)

    plan_release_parser = subparsers.add_parser(
        "plan-release",
        help=(
            "Plan physical release shards from current site "
            "inventory without uploading or deleting assets."
        ),
    )
    plan_release_parser.add_argument("--repo-root", type=Path, default=repo_root)
    plan_release_parser.add_argument("--site-id", default="default")
    plan_release_parser.add_argument(
        "--output", type=Path, default=repo_root / ".tmp" / "release-plan.json"
    )
    plan_release_parser.add_argument("--release-tag-prefix", default=None)
    plan_release_parser.set_defaults(handler=command_plan_release)

    audit_parser = subparsers.add_parser(
        "audit-catalog",
        help=(
            "Audit every provider record and current bundle for identity coverage and mixed groups."
        ),
    )
    audit_parser.add_argument("--repo-root", type=Path, default=repo_root)
    audit_parser.add_argument("--site-id", default="default")
    audit_parser.add_argument(
        "--output", type=Path, default=repo_root / ".tmp" / "catalog-audit.json"
    )
    audit_parser.add_argument("--strict", action="store_true")
    audit_parser.set_defaults(handler=command_audit_catalog)

    collision_parser = subparsers.add_parser(
        "repair-mirror-collisions", help="Audit or re-fetch source URLs sharing a mirror locator."
    )
    collision_parser.add_argument("--repo-root", type=Path, default=repo_root)
    collision_parser.add_argument("--site-id", default="default")
    collision_parser.add_argument("--apply", action="store_true")
    collision_parser.add_argument(
        "--output", type=Path, default=repo_root / ".tmp" / "mirror-collisions.json"
    )
    collision_parser.set_defaults(handler=command_repair_mirror_collisions)

    files_parser = subparsers.add_parser(
        "audit-files", help="Verify local ZIP structure, catalog coverage, and optional checksums."
    )
    files_parser.add_argument("--repo-root", type=Path, default=repo_root)
    files_parser.add_argument("--site-id", default="default")
    files_parser.add_argument("--verify-content", action="store_true")
    files_parser.add_argument(
        "--release-tag",
        default=None,
        help="Audit only the archives assigned to this release shard.",
    )
    files_parser.add_argument(
        "--prune-redundant",
        action="store_true",
        help="Verify all content, then remove only extras fully covered by active archives.",
    )
    files_parser.add_argument("--output", type=Path, default=repo_root / ".tmp" / "file-audit.json")
    files_parser.add_argument(
        "--isolate-unreferenced",
        action="store_true",
        help="Move obsolete archives to the site's recovery directory after verification.",
    )
    files_parser.set_defaults(handler=command_audit_files)

    history_audit_parser = subparsers.add_parser(
        "history-audit",
        help=(
            "Audit event-level raw, normalized, mirror, "
            "publication, and optional official-source coverage."
        ),
    )
    history_audit_parser.add_argument("--repo-root", type=Path, default=repo_root)
    history_audit_parser.add_argument("--site-id", default="default")
    history_audit_parser.add_argument("--provider", nargs="*", default=None)
    history_audit_parser.add_argument("--probe-sources", action="store_true")
    history_audit_parser.add_argument("--strict", action="store_true")
    history_audit_parser.add_argument(
        "--skip-mirror-check",
        action="store_true",
        help=(
            "Audit only the checked-in dimensions; use when "
            "the gitignored mirror tree is unavailable (e.g. CI)."
        ),
    )
    history_audit_parser.add_argument(
        "--output", type=Path, default=repo_root / ".tmp" / "history-audit.json"
    )
    history_audit_parser.set_defaults(handler=command_audit_history)

    migrate_catalog_parser = subparsers.add_parser(
        "migrate-catalog",
        help="Reclassify all retained provider state into exam-identity-v2 without network access.",
    )
    migrate_catalog_parser.add_argument("--repo-root", type=Path, default=repo_root)
    migrate_catalog_parser.add_argument("--site-id", default="default")
    migrate_catalog_parser.add_argument("--provider", default=None)
    migrate_catalog_parser.set_defaults(handler=command_migrate_catalog)

    publish_site_parser = subparsers.add_parser(
        "publish-site",
        help="Build local site ZIPs and metadata without uploading or deploying.",
        description=(
            "Build local site ZIPs and metadata. Upload and deployment are separate operations."
        ),
    )
    publish_site_parser.add_argument("--repo-root", type=Path, default=repo_root)
    publish_site_parser.add_argument("--site-id", default="default")
    publish_site_parser.add_argument(
        "--repository",
        required=True,
        help="Repository name used to generate download URLs in local metadata.",
    )
    publish_site_parser.add_argument("--publish-plan", type=Path, default=None)
    publish_site_parser.add_argument(
        "--retain-existing-download",
        action="append",
        default=[],
        metavar="BUNDLE_ID",
        help="Keep the exact existing ZIP URL and bytes while replacing its publication identity.",
    )
    publish_site_parser.add_argument(
        "--download-affected-bundles",
        action="store_true",
        default=False,
        help=(
            "Download previous affected release ZIPs using "
            "the current site assignments before publishing."
        ),
    )
    publish_site_parser.set_defaults(handler=command_publish_site)

    review_parser = subparsers.add_parser(
        "review-queue",
        help="Expand one provider's review records without loading papers.",
    )
    review_parser.add_argument("--repo-root", type=Path, default=repo_root)
    review_parser.add_argument("--provider", default="moex")
    review_parser.add_argument("--output", type=Path, default=None)
    review_parser.set_defaults(handler=command_review_queue)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Commands hold millions of live catalog records. The default threshold made
    # the collector rescan them all, for about a quarter of a publication's time.
    gc.set_threshold(200_000, 50, 100)
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = cast(Callable[[argparse.Namespace], int], args.handler)
    return handler(args)

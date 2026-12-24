"""Validate persisted JSON artifacts against their versioned contracts."""

from __future__ import annotations

import json
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import sys
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.providers.hce_tcu.evidence import annual_papers_path as tcu_annual_papers_path, validate_annual_papers as validate_tcu_annual_papers
from app.providers.post_recruit.evidence import native_papers_path as postal_native_papers_path, validate_native_papers as validate_postal_native_papers
from app.providers.wdasec_skill.papers import native_papers_path, validate_native_papers
from app.retained_downloads import (
    load_retained_downloads,
    load_retained_sources,
    retained_downloads_path,
    retained_sources_path,
)
from app.paths import site_paths
from app.site_registry import get_site_config
from app.review_queue import decode_review_queue
from app.moex_identity_evidence import moex_evidence_path, validate_moex_category_evidence
from app.tqc_identity_evidence import tqc_evidence_path, validate_tqc_identity_evidence
from app.providers.twc_recruit.identity import archive_identity_path, validate_archive_identities
from app.providers.twc_recruit.archive import native_archive_path, validate_native_archives
from app.providers.teacher_qual.evidence import fallback_path, validate_archive_fallbacks
from app.providers.sfi_cert.evidence import native_papers_path as sfi_native_papers_path, validate_native_papers as validate_sfi_native_papers
from app.providers.ipas_cert.evidence import native_documents_path as ipas_native_documents_path, validate_native_documents as validate_ipas_native_documents
from app.providers.taigi_cert.evidence import native_materials_path as taigi_native_materials_path, validate_native_resources as validate_taigi_native_resources
from app.providers.tocfl_cert.evidence import native_materials_path as tocfl_native_materials_path, validate_native_resources as validate_tocfl_native_resources
from app.providers.teacher_qual.archive import (
    native_archive_path as teacher_native_archive_path,
    validate_native_archives as validate_teacher_native_archives,
)
from app.providers.moea_recruit.evidence import (
    native_roles_path,
    source_conflicts_path,
    validate_native_role_evidence,
)
from app.hakka_identity import (
    hakka_conflicts_path,
    hakka_historical_grades_path,
    validate_hakka_conflicts,
    validate_hakka_historical_grades,
)
from app.providers.hce_nthu.identity import annual_papers_path, validate_annual_papers
from app.providers.hce_cmu.identity import annual_papers_path as cmu_annual_papers_path, validate_annual_papers as validate_cmu_annual_papers
from app.providers.hce_nsysu.evidence import native_selections_path, validate_native_selections
from app.paths import provider_paths
from app.provider_index import load_provider_index
from app.source_revisions import load_source_revisions, revision_journal_path
from app.source_revision_review import reference_revision_evidence_path, validate_reference_revision_evidence
from app.taipower_file_roles import taipower_corrections_path, validate_taipower_corrections
from app.providers.special_admission.evidence import (
    corrections_path as special_admission_corrections_path,
    validate_corrections as validate_special_admission_corrections,
)

from app.providers.tcte_tve.evidence import (
    corrections_path as tcte_corrections_path,
    validate_corrections as validate_tcte_corrections,
)

from app.providers.tcte_tve.identity import group_identity_path, validate_group_evidence
from app.providers.tcte_tve.booklets import shared_booklets_path, validate_shared_booklets
from app.providers.taisugar_recruit.evidence import (
    native_roles_path as taisugar_native_roles_path,
    validate_native_roles as validate_taisugar_native_roles,
)
from app.providers.moex.file_roles import question_references_path, validate_question_references
from app.providers.taisugar_recruit.annual import annual_exams_path as taisugar_annual_exams_path, validate_written_exams as validate_taisugar_written_exams
from app.providers.teacher_recruit_taoyuan_elementary.evidence import (
    native_papers_path as taoyuan_native_papers_path,
    validate_native_papers as validate_taoyuan_native_papers,
)
from app.providers.teacher_recruit_newtaipei.archive_plan import (
    native_archives_path as newtaipei_native_archives_path,
    validate_native_archives as validate_newtaipei_native_archives,
)
from app.providers.teacher_recruit_newtaipei.evidence import (
    native_programmes_path as newtaipei_native_programmes_path,
    validate_native_programmes,
)
from app.providers.teacher_recruit_taipei_junior.evidence import (
    native_programmes_path as taipei_junior_native_programmes_path,
    validate_native_programmes as validate_taipei_junior_native_programmes,
)
from app.providers.teacher_recruit_taipei_elementary.evidence import (
    native_programmes_path as taipei_elementary_native_programmes_path,
    validate_native_programmes as validate_taipei_elementary_native_programmes,
)
from app.providers.teacher_recruit_kaohsiung.evidence import (
    native_programmes_path as kaohsiung_native_programmes_path,
    validate_native_programmes as validate_kaohsiung_native_programmes,
)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc


def _validate(validator: Draft202012Validator, payload: Any, label: str) -> None:
    try:
        validator.validate(payload)
    except ValidationError as exc:
        raise ValueError(f"{label}{exc.json_path.removeprefix('$')}: {exc.message}") from exc


def _load_validators(repo_root: Path) -> dict[str, Draft202012Validator]:
    schema_dir = repo_root / "schemas"
    documents: dict[str, dict[str, Any]] = {}
    for path in sorted(schema_dir.glob("*.json")):
        schema = _read_json(path)
        Draft202012Validator.check_schema(schema)
        documents[path.name] = schema
    registry = Registry().with_resources(
        (
            schema.get("$id", f"https://tw-exam.invalid/schemas/{name}"),
            Resource.from_contents(schema, default_specification=DRAFT202012),
        )
        for name, schema in documents.items()
    )
    return {
        name: Draft202012Validator(
            schema, registry=registry, format_checker=Draft202012Validator.FORMAT_CHECKER,
        )
        for name, schema in documents.items()
    }

def _validate_site_and_evidence(repo_root: Path) -> None:
    schemas = _load_validators(repo_root)
    site_dir = repo_root / "data" / "sites" / "default"
    bundles = _read_json(site_dir / "bundles.json")
    if not isinstance(bundles, dict) or type(bundles.get("schema_version")) is not int or bundles["schema_version"] not in {2, 3} or not isinstance(bundles.get("bundles"), list):
        raise ValueError("data/sites/default/bundles.json: expected a supported bundle inventory")
    for index, bundle in enumerate(bundles["bundles"]):
        version = bundle.get("schema_version")
        if type(version) is not int or version not in {2, 3}:
            raise ValueError(f"Unsupported site bundle record version: {index}")
        if version == 3 and bundles["schema_version"] != 3:
            raise ValueError("Reviewed source material requires site bundle inventory v3")
        _validate(schemas[f"bundle-v{version}.schema.json"], bundle, f"data/sites/default/bundles.json.bundles[{index}]")

    frontend_path = site_dir / "frontend-bundles.json"
    frontend = _read_json(frontend_path)
    version = frontend.get("schema_version")
    if type(version) is not int or version not in {2, 3}:
        raise ValueError("Unsupported frontend feed version")
    _validate(schemas[f"frontend-bundle-feed-v{version}.schema.json"], frontend, str(frontend_path.relative_to(repo_root)))

    validate_native_papers(repo_root)
    wda_evidence_path = native_papers_path(repo_root)
    wda_evidence = _read_json(wda_evidence_path)
    artifacts = (
        (wda_evidence_path, f"wdasec-native-paper-facts-v{wda_evidence['schema_version']}.schema.json"),
        (postal_native_papers_path(repo_root), "post-native-papers-v1.schema.json"),
        (taoyuan_native_papers_path(repo_root), "taoyuan-elementary-native-papers-v1.schema.json"),
        (newtaipei_native_archives_path(repo_root), "newtaipei-native-archives-v1.schema.json"),
        (newtaipei_native_programmes_path(repo_root), "newtaipei-native-programmes-v1.schema.json"),
        (taipei_junior_native_programmes_path(repo_root), "taipei-junior-native-programmes-v1.schema.json"),
        (taipei_elementary_native_programmes_path(repo_root), "taipei-elementary-native-programmes-v1.schema.json"),
        (kaohsiung_native_programmes_path(repo_root), "kaohsiung-native-programmes-v1.schema.json"),
        (tcu_annual_papers_path(repo_root), "tcu-annual-papers-v1.schema.json"),
        (site_dir / "release-assets.json", f"release-assets-v{_read_json(site_dir / 'release-assets.json')['schema_version']}.schema.json"),
        (repo_root / "catalog" / "source-inventory.json", "source-inventory.schema.json"),
        (moex_evidence_path(repo_root), "moex-category-identity-v1.schema.json"),
        (tqc_evidence_path(repo_root), "tqc-sample-identity-v1.schema.json"),
        (annual_papers_path(repo_root), "nthu-annual-papers-v1.schema.json"),
        (cmu_annual_papers_path(repo_root), "cmu-annual-papers-v1.schema.json"),
        (native_selections_path(repo_root), "nsysu-native-selections-v1.schema.json"),
        (archive_identity_path(repo_root), "twc-archive-identity-v1.schema.json"),
        (native_archive_path(repo_root), "twc-archive-papers-v1.schema.json"),
        (hakka_conflicts_path(repo_root), "hakka-native-conflicts-v1.schema.json"),
        (hakka_historical_grades_path(repo_root), "hakka-historical-grades-v1.schema.json"),
        (taipower_corrections_path(repo_root), "taipower-answer-corrections-v1.schema.json"),
        (special_admission_corrections_path(repo_root), "special-admission-answer-corrections-v1.schema.json"),
        (tcte_corrections_path(repo_root), "tcte-answer-corrections-v1.schema.json"),
        (group_identity_path(repo_root), "tcte-group-identity-v1.schema.json"),
        (shared_booklets_path(repo_root), "tcte-shared-booklets-v1.schema.json"),
        (question_references_path(repo_root), "moex-native-question-references-v1.schema.json"),
        (taisugar_native_roles_path(repo_root), "taisugar-native-file-roles-v2.schema.json"),
        (taisugar_annual_exams_path(repo_root), "taisugar-annual-written-exams-v2.schema.json"),
        (source_conflicts_path(repo_root), "moea-source-label-conflicts-v1.schema.json"),
        (native_roles_path(repo_root), "moea-native-file-roles-v1.schema.json"),
        (fallback_path(repo_root), "teacher-qual-archive-fallbacks-v1.schema.json"),
        (sfi_native_papers_path(repo_root), "sfi-native-papers-v1.schema.json"),
        (ipas_native_documents_path(repo_root), "ipas-native-documents-v1.schema.json"),
        (taigi_native_materials_path(repo_root), "taigi-native-materials-v1.schema.json"),
        (tocfl_native_materials_path(repo_root), "tocfl-native-materials-v1.schema.json"),
        (teacher_native_archive_path(repo_root), "teacher-qual-archive-papers-v1.schema.json"),
        (reference_revision_evidence_path(repo_root), "source-revision-reference-v1.schema.json"),
    )
    for path, schema_name in artifacts:
        _validate(schemas[schema_name], _read_json(path), str(path.relative_to(repo_root)))
    retained_path = retained_downloads_path(site_paths(repo_root, "default"))
    if retained_path.exists():
        _validate(schemas["retained-downloads-v1.schema.json"], _read_json(retained_path), str(retained_path.relative_to(repo_root)))
        retained = load_retained_downloads(site_paths(repo_root, "default"))
        sources_path = retained_sources_path(site_paths(repo_root, "default"))
        _validate(schemas["retained-download-sources-v1.schema.json"], _read_json(sources_path), str(sources_path.relative_to(repo_root)))
        recorded = load_retained_sources(site_paths(repo_root, "default"))
        if {download.asset_name: download.checksum for download in retained} != {
            name: entry["checksum"] for name, entry in recorded.items()
        }:
            raise SystemExit(f"{sources_path.relative_to(repo_root)} must record exactly the retained downloads")
    validate_moex_category_evidence(repo_root)
    validate_tqc_identity_evidence(repo_root)
    validate_tcu_annual_papers(repo_root)
    validate_postal_native_papers(repo_root)
    validate_taoyuan_native_papers(repo_root)
    validate_newtaipei_native_archives(repo_root)
    validate_native_programmes(repo_root)
    validate_taipei_junior_native_programmes(repo_root)
    validate_taipei_elementary_native_programmes(repo_root)
    validate_kaohsiung_native_programmes(repo_root)
    validate_annual_papers(repo_root)
    validate_cmu_annual_papers(repo_root)
    for plan_path in sorted((repo_root / "data/providers/hce_nsysu/native-selections").glob("*.json")):
        _validate(schemas["compiled-pdf-selection-v1.schema.json"], _read_json(plan_path), str(plan_path.relative_to(repo_root)))
    validate_native_selections(repo_root)
    validate_archive_identities(repo_root)
    validate_native_archives(repo_root)
    validate_hakka_conflicts(repo_root)
    validate_hakka_historical_grades(repo_root)
    validate_taipower_corrections(repo_root)
    validate_special_admission_corrections(repo_root)
    validate_tcte_corrections(repo_root)
    validate_shared_booklets(repo_root)
    validate_question_references(repo_root)
    validate_taisugar_native_roles(repo_root)
    validate_taisugar_written_exams(repo_root)
    validate_group_evidence(repo_root)
    validate_native_role_evidence(repo_root)
    validate_archive_fallbacks(repo_root)
    validate_sfi_native_papers(repo_root)
    validate_ipas_native_documents(repo_root)
    validate_taigi_native_resources(repo_root)
    validate_tocfl_native_resources(repo_root)
    validate_teacher_native_archives(repo_root)
    validate_reference_revision_evidence(repo_root)


def _validate_provider(repo_root: Path, provider_id: str) -> bool:
    """Validate one provider's files; return whether it has papers."""
    schemas = _load_validators(repo_root)
    provider = provider_paths(repo_root, provider_id)
    index = load_provider_index(provider)
    if index is not None:
        _validate(schemas[f"provider-index-v{index['schema_version']}.schema.json"], index, str(provider.index_path.relative_to(repo_root)))
    revision_path = revision_journal_path(provider)
    if revision_path.exists():
        load_source_revisions(provider)
        journal = _read_json(revision_path)
        _validate(schemas[f"provider-source-revisions-v{journal['schema_version']}.schema.json"], journal, str(revision_path.relative_to(repo_root)))
    review_path = repo_root / "data/providers" / provider_id / "review-queue.json"
    if review_path.exists():
        payload = _read_json(review_path)
        _validate(schemas["review-queue-v2.schema.json"], payload, str(review_path.relative_to(repo_root)))
        decode_review_queue(payload, provider_id)
    status = repo_root / "data" / "providers" / provider_id / "sync-status.json"
    if status.is_file():
        _validate(schemas["provider-sync-status-v1.schema.json"], _read_json(status), str(status.relative_to(repo_root)))
    paper_dir = repo_root / "data" / "providers" / provider_id / "papers"
    year_files = [path for path in paper_dir.glob("*.json") if path.stem.isdigit()]
    if not year_files:
        return False
    latest = max(year_files, key=lambda path: int(path.stem))
    papers = _read_json(latest)
    if not isinstance(papers, list):
        raise ValueError(f"{latest.relative_to(repo_root)}: expected a paper array")
    for path in year_files:
        records = papers if path == latest else _read_json(path)
        if not isinstance(records, list):
            raise ValueError(f"{path.relative_to(repo_root)}: expected a paper array")
        for index, paper in enumerate(records):
            version = paper.get("schema_version")
            if type(version) is not int or version not in {2, 3}:
                raise ValueError(f"Unsupported normalized paper version: {path}[{index}]")
            if version == 2 and paper.get("source_material") is not None:
                raise ValueError(f"Reviewed source material requires normalized paper v3: {path}[{index}]")
            if path == latest or version == 3:
                _validate(schemas[f"normalized-paper-v{version}.schema.json"], paper, f"{path.relative_to(repo_root)}[{index}]")
    for path in provider.exams_dir.glob("*.json"):
        for page_index, page in enumerate(_read_json(path)):
            for record in [page, *page.get("papers", []), *page.get("attachments", [])]:
                if record.get("source_material") is not None:
                    _validate(schemas["source-material-v1.schema.json"], record["source_material"], f"{path.relative_to(repo_root)}[{page_index}].source_material")
    return True


def validate_schemas(repo_root: Path = ROOT) -> tuple[int, int, list[str]]:
    provider_ids = get_site_config("default").provider_ids
    # Each task reads its own files. MOEX is the longest, so it must not start last.
    by_size = sorted(
        provider_ids,
        key=lambda provider_id: -sum(
            path.stat().st_size
            for path in (repo_root / "data/providers" / provider_id).rglob("*.json")
        ),
    )
    with ProcessPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as pool:
        site = pool.submit(_validate_site_and_evidence, repo_root)
        providers = {
            provider_id: pool.submit(_validate_provider, repo_root, provider_id)
            for provider_id in by_size
        }
        site.result()
        has_papers = {provider_id: providers[provider_id].result() for provider_id in provider_ids}
    without_papers = [provider_id for provider_id, found in has_papers.items() if not found]
    schema_count = len(list((repo_root / "schemas").glob("*.json")))
    return schema_count, len(provider_ids) - len(without_papers), without_papers


if __name__ == "__main__":
    try:
        schema_count, provider_count, without_papers = validate_schemas()
    except ValueError as exc:
        print(f"schema validation failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(
        f"validated {schema_count} schemas, site bundles/feed/release assets, source inventory, "
        f"and current paper files for {provider_count} providers"
    )
    if without_papers:
        print(f"registered providers without paper files: {', '.join(without_papers)}")

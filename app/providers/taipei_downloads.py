"""Taipei's shared government attachment transport and filename contract.

Programme, school-level and file-role decisions remain with each source adapter.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import parse_qs, unquote, urlsplit

from app.models import ExamOption, ParsedPaper, SourceExamPage
from app.providers.base import ResponseMetadata
from app.providers.http import Http, links, request_url


@dataclass(frozen=True)
class PaperDownload:
    subject_name: str
    subject_code: str
    file_type: str
    url: str


def group_paper_files(
    downloads: Iterable[PaperDownload],
) -> dict[tuple[str, str], dict[str, str]]:
    """Collapse repeated links; competing native files require source review."""
    grouped: dict[tuple[str, str], dict[str, str]] = {}
    for download in downloads:
        key = (download.subject_code, download.subject_name)
        files = grouped.setdefault(key, {})
        previous = files.get(download.file_type)
        if previous is not None and previous != download.url:
            raise ValueError(
                f"Competing Taipei downloads for {download.subject_name}: {download.file_type}"
            )
        files[download.file_type] = download.url
    return grouped


def download_name(url: str) -> str:
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    for key in ("n", "u"):
        encoded = query.get(key, [""])[0]
        if encoded:
            encoded = unquote(encoded)
            padding = "=" * (-len(encoded) % 4)
            decoded = base64.b64decode(encoded + padding).decode("utf-8", "replace")
            return PurePosixPath(decoded).name
    return PurePosixPath(unquote(parts.path)).name


def official_pdf_downloads(html: str, *, page_url: str) -> Iterator[tuple[str, str]]:
    for _label, url in links(html, page_url):
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.netloc.casefold() != "www-ws.gov.taipei"
            or parts.path.casefold() != "/download.ashx"
        ):
            continue
        name = download_name(url)
        if name.lower().endswith(".pdf"):
            yield name, url


class TaipeiRecruitClient:
    """One reviewed article page for each year; each programme reads its own file names."""

    provider_id: str
    programme: str
    category: str
    user_agent: str
    known_article_urls: dict[int, str]
    parse_downloads: Callable[..., list[PaperDownload]]

    def __init__(
        self,
        article_urls_by_year: dict[int, str] | None = None,
        article_html_by_year: dict[int, str] | None = None,
    ) -> None:
        self.article_urls_by_year = article_urls_by_year or self.known_article_urls
        self.article_html_by_year = article_html_by_year or {}
        self.http = Http(self.provider_id, max_attempts=1, user_agent=self.user_agent)

    @property
    def exam_code_prefix(self) -> str:
        return self.provider_id.replace("_", "-")

    def _fetch_text(self, url: str) -> str:
        return self.http.get_text(request_url(url), encoding="utf-8-sig")

    def _article_html(self, year_ad: int) -> str:
        if year_ad not in self.article_html_by_year:
            self.article_html_by_year[year_ad] = self._fetch_text(
                self.article_urls_by_year[year_ad]
            )
        return self.article_html_by_year[year_ad]

    def discover_available_years(self) -> list[int]:
        return sorted(self.article_urls_by_year, reverse=True)

    def discover_exams(self, year_ad: int) -> list[ExamOption]:
        if year_ad not in self.article_urls_by_year:
            return []
        year_roc = year_ad - 1911
        return [
            ExamOption(
                code=f"{self.exam_code_prefix}-{year_roc}",
                year_ad=year_ad,
                year_roc=year_roc,
                label=f"{year_roc}學年度{self.category}",
            )
        ]

    def build_discovery_year_url(self, year_ad: int) -> str:
        return self.article_urls_by_year[year_ad]

    def build_discovery_exam_url(self, exam_code: str, year_ad: int) -> str:
        expected_code = f"{self.exam_code_prefix}-{year_ad - 1911}"
        if exam_code != expected_code:
            raise ValueError(
                f"Unexpected {self.programme} discovery exam code for {year_ad}: {exam_code}"
            )
        return self.article_urls_by_year[year_ad]

    def fetch_exam_page(self, exam_code: str, year_ad: int) -> SourceExamPage:
        year_roc = year_ad - 1911
        page_url = self.build_discovery_exam_url(exam_code, year_ad)
        papers_by_subject = group_paper_files(
            self.parse_downloads(self._article_html(year_ad), page_url=page_url)
        )
        papers = [
            ParsedPaper(
                category_raw=self.category,
                category_code=str(year_roc),
                subject_code=subject_code,
                subject_name_raw=subject_name,
                files=files,
            )
            for (subject_code, subject_name), files in sorted(papers_by_subject.items())
        ]
        return SourceExamPage(
            source_exam_id=exam_code,
            year_ad=year_ad,
            year_roc=year_roc,
            exam_name_raw=f"{year_roc}學年度{self.category}",
            attachments=[],
            papers=papers,
            provider_id=self.provider_id,
        )

    def head(self, url: str) -> ResponseMetadata:
        return self.http.head(request_url(url))


def subject_code(subject_name: str, known_codes: dict[str, str]) -> str:
    if subject_name in known_codes:
        return known_codes[subject_name]
    digest = hashlib.sha1(subject_name.encode("utf-8")).hexdigest()[:8]
    return f"subject-{digest}"

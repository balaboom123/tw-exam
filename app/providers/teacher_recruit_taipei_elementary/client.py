from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from app.providers.base import DownloadedFile
from app.providers.http import links, request_url
from app.providers.taipei_downloads import PaperDownload as TaipeiElementaryDownload
from app.providers.taipei_downloads import TaipeiRecruitClient, official_pdf_downloads, subject_code
from app.providers.taipei_downloads import download_name as _decode_download_name
from app.providers.teacher_recruit_taipei_elementary.evidence import annual_exams

USER_AGENT = "Mozilla/5.0 (compatible; teacher-recruit-taipei-elementary-mirror/1.0)"
CANONICAL_CATEGORY = "臺北市國小教師甄試"
ARTICLE_URLS_BY_YEAR = {exam.year_roc + 1911: exam.paper_article_url for exam in annual_exams()}
SUBJECT_CODES = {
    "基礎類科知能": "basic-category-knowledge",
    "普通科": "general",
    "英語科": "english",
    "體育科": "physical-education",
    "音樂科": "music",
    "視覺藝術科": "visual-arts",
    "輔導科": "counseling",
    "資訊科技科": "information-technology",
    "閩南語": "taiwanese-minnan",
    "閩南語科": "taiwanese-minnan",
    "特教科(身障)": "special-education-disability",
    "特教科(資優)": "special-education-gifted",
    "自然科": "science",
}


def _subject_name(file_name: str) -> str:
    value = re.sub(r"\.pdf$", "", file_name, flags=re.IGNORECASE)
    value = re.sub(r"^\d+(?:\.\d+)?", "", value)
    value = re.sub(r"[_\s-]*含答案$", "", value)
    return value.strip(" _-")


def parse_downloads(html: str, *, page_url: str) -> list[TaipeiElementaryDownload]:
    downloads: list[TaipeiElementaryDownload] = []
    for file_name, url in official_pdf_downloads(html, page_url=page_url):
        if "含答案" not in file_name:
            continue
        subject_name = _subject_name(file_name)
        downloads.append(
            TaipeiElementaryDownload(
                subject_name=subject_name,
                subject_code=subject_code(subject_name, SUBJECT_CODES),
                file_type="question_answer",
                url=url,
            )
        )
    return downloads


class TaipeiElementaryRecruitClient(TaipeiRecruitClient):
    provider_id = "teacher_recruit_taipei_elementary"
    programme = "Taipei elementary"
    category = CANONICAL_CATEGORY
    user_agent = USER_AGENT
    known_article_urls = ARTICLE_URLS_BY_YEAR
    parse_downloads = staticmethod(parse_downloads)

    def __init__(
        self,
        article_urls_by_year: dict[int, str] | None = None,
        article_html_by_year: dict[int, str] | None = None,
    ) -> None:
        super().__init__(article_urls_by_year, article_html_by_year)
        self.notice_html_by_url: dict[str, str] = {}

    def pdf_downloads(self, page_url: str) -> list[tuple[str, str]]:
        year = next((y for y, url in self.article_urls_by_year.items() if url == page_url), None)
        if year is not None:
            html = self._article_html(year)
        else:
            if page_url not in self.notice_html_by_url:
                self.notice_html_by_url[page_url] = self._fetch_text(page_url)
            html = self.notice_html_by_url[page_url]
        downloads = list(official_pdf_downloads(html, page_url=page_url))
        if page_url == "https://primary.tp.edu.tw/Home/Index_Ann":
            for _title, url in links(html, page_url):
                parts = urlsplit(url)
                query = parse_qs(parts.query)
                name = query.get("file", [""])[0]
                if (
                    parts.scheme == "https"
                    and parts.netloc == "primary.tp.edu.tw"
                    and parts.path == "/Home/AnnDownload"
                    and name.endswith(".pdf")
                    and "類科" in name
                    and "錄取名額" in name
                ):
                    downloads.append((name, url))
        return list(dict.fromkeys(downloads))

    def download_file(self, url: str) -> DownloadedFile:
        download = self.http.download(request_url(url), content_disposition_name=False)
        name = (
            parse_qs(urlsplit(url).query).get("file", [""])[0]
            if urlsplit(url).netloc == "primary.tp.edu.tw"
            else _decode_download_name(url)
        )
        return DownloadedFile(
            data=download.data,
            content_type=download.content_type,
            file_name=name,
        )

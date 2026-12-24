from __future__ import annotations

import re

from app.providers.base import DownloadedFile
from app.providers.http import request_url
from app.providers.taipei_downloads import PaperDownload as TaipeiJuniorDownload
from app.providers.taipei_downloads import TaipeiRecruitClient, official_pdf_downloads, subject_code
from app.providers.taipei_downloads import download_name as _decode_download_name
from app.providers.teacher_recruit_taipei_junior.evidence import (
    CANONICAL_CATEGORY,
    annual_exams,
)

USER_AGENT = "Mozilla/5.0 (compatible; teacher-recruit-taipei-junior-mirror/1.0)"
ARTICLE_URLS_BY_YEAR = {exam.year_roc + 1911: exam.paper_article_url for exam in annual_exams()}
SUBJECT_CODES = {
    "國文": "guo-wen",
    "英文": "ying-wen",
    "數學": "shu-xue",
    "理化": "li-hua",
    "生物": "sheng-wu",
    "地理": "di-li",
    "體育": "ti-yu",
    "健康教育": "jian-kang-jiao-yu",
    "公民與社會": "gong-min-yu-she-hui",
    "本土語(閩南語)": "ben-tu-yu-min-nan-yu",
}


def _subject_name(file_name: str) -> str:
    value = re.sub(r"\.pdf$", "", file_name, flags=re.IGNORECASE)
    value = re.sub(r"(試題|答案)(?:\s*[-－]?\s*完稿)?$", "", value)
    return value.strip()


def parse_downloads(html: str, *, page_url: str) -> list[TaipeiJuniorDownload]:
    downloads: list[TaipeiJuniorDownload] = []
    for file_name, url in official_pdf_downloads(html, page_url=page_url):
        if "疑義" in file_name or ("試題" not in file_name and "答案" not in file_name):
            continue
        subject_name = _subject_name(file_name)
        downloads.append(
            TaipeiJuniorDownload(
                subject_name=subject_name,
                subject_code=subject_code(subject_name, SUBJECT_CODES),
                file_type="answer" if "答案" in file_name else "question",
                url=url,
            )
        )
    return downloads


class TaipeiJuniorRecruitClient(TaipeiRecruitClient):
    provider_id = "teacher_recruit_taipei_junior"
    programme = "Taipei junior"
    category = CANONICAL_CATEGORY
    user_agent = USER_AGENT
    known_article_urls = ARTICLE_URLS_BY_YEAR
    parse_downloads = staticmethod(parse_downloads)

    def pdf_downloads(self, page_url: str) -> list[tuple[str, str]]:
        return list(official_pdf_downloads(self._fetch_text(page_url), page_url=page_url))

    def download_file(self, url: str) -> DownloadedFile:
        download = self.http.download(request_url(url), content_disposition_name=False)
        return DownloadedFile(
            data=download.data,
            content_type=download.content_type,
            file_name=_decode_download_name(url),
        )

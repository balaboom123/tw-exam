"""The Taipower site's exam download listing, shared by its two hiring programmes.

Structure (as of 2025):
  <ul>
    <li>
      <p class="title">NNN年...</p>
      <div class="drawerBox">
        <ul class="fileDownload">
          <li>
            <span class="name">Label</span>
            <ul class="downloadFiles">
              <li><a download href="/media/...?mediaDL=true">...</a></li>
"""

from __future__ import annotations

import re
from collections.abc import Callable
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse, urlsplit, urlunsplit

_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)


class _ListingParser(HTMLParser):
    def __init__(self, base_url: str, normalize: Callable[[str], str]) -> None:
        super().__init__()
        self.base_url = base_url
        self.normalize = normalize
        self.sections: list[tuple[str, list[tuple[str, str]]]] = []
        self._in_title_p = False
        self._title_parts: list[str] = []
        self._in_name_span = False
        self._name_parts: list[str] = []
        self._title = ""
        self._name = ""
        self._downloads: list[tuple[str, str]] = []

    def flush(self) -> None:
        if self._title and self._downloads:
            self.sections.append((self._title, self._downloads))
        self._downloads = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        if tag == "p" and "title" in classes:
            self.flush()
            self._in_title_p = True
            self._title_parts = []
        elif tag == "span" and "name" in classes:
            self._in_name_span = True
            self._name_parts = []
        elif tag == "a" and "download" in values and (href := values.get("href") or ""):
            label = self._name or self.normalize(unquote(Path(urlparse(href).path).stem))
            self._downloads.append((label, urljoin(self.base_url, href)))

    def handle_data(self, data: str) -> None:
        if self._in_title_p:
            self._title_parts.append(data)
        elif self._in_name_span:
            self._name_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self._in_title_p:
            self._title = self.normalize("".join(self._title_parts))
            self._in_title_p = False
        if tag == "span" and self._in_name_span:
            self._name = self.normalize("".join(self._name_parts))
            self._in_name_span = False


def listing_sections(
    html: str, *, base_url: str, normalize: Callable[[str], str]
) -> list[tuple[str, list[tuple[str, str]]]]:
    """Return each titled section with its (label, URL) downloads."""
    parser = _ListingParser(base_url, normalize)
    parser.feed(html)
    parser.close()
    parser.flush()
    return parser.sections


def parse_listing_page_numbers(html: str, listing_url: str) -> set[int]:
    """Return pagination links for the same official listing route."""
    expected = urlsplit(listing_url)
    pages: set[int] = set()
    for raw_href in _HREF_RE.findall(html):
        candidate = urlsplit(urljoin(listing_url, unescape(raw_href)))
        if candidate.netloc != expected.netloc or candidate.path != expected.path:
            continue
        for raw_page in parse_qs(candidate.query).get("Page", []):
            try:
                pages.add(int(raw_page))
            except ValueError:
                continue
    return pages


def quote_url_for_request(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            quote(unquote(parts.path), safe="/%"),
            quote(unquote(parts.query), safe="=&%"),
            quote(unquote(parts.fragment), safe="%"),
        )
    )

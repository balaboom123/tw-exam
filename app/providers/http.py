"""Shared HTTP transport for provider adapters."""

from __future__ import annotations

import math
import random
import re
import ssl
import time
from datetime import UTC, datetime
from email.message import Message
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPResponse, IncompleteRead
from http.cookiejar import CookieJar
from pathlib import Path
from threading import Lock
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlparse, urlsplit, urlunsplit
from urllib.request import (
    BaseHandler,
    HTTPCookieProcessor,
    HTTPSHandler,
    Request,
    build_opener,
    urlopen,
)

from app.providers.base import DownloadedFile, ResponseMetadata

_HEADER_CHARSET = re.compile(r"charset=['\"]?\s*([a-zA-Z0-9_-]+)", re.IGNORECASE)
_HTML_CHARSET = re.compile(rb"<meta[^>]+charset=['\"]?\s*([a-zA-Z0-9_-]+)", re.IGNORECASE)
_RETRY_STATUSES = {408, 425, 429}


def decode_html(raw: bytes, content_type: str = "", *, encoding: str | None = None) -> str:
    """Decode a retained response with the same charset policy as live HTML."""
    if encoding is not None:
        return raw.decode(encoding, "replace")
    header_match = _HEADER_CHARSET.search(content_type)
    html_match = _HTML_CHARSET.search(raw[:2048])
    declared = [header_match.group(1) if header_match else ""]
    declared.append(html_match.group(1).decode("ascii") if html_match else "")
    for charset in (*declared, "utf-8", "big5", "cp950"):
        if not charset:
            continue
        try:
            return raw.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


class _Links(HTMLParser):
    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.items: list[tuple[str, str]] = []
        self.href = ""
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.href = dict(attrs).get("href") or ""
            self.parts = []

    def handle_data(self, data: str) -> None:
        if self.href:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.href:
            self.items.append(
                (" ".join(unescape("".join(self.parts)).split()), urljoin(self.base_url, self.href))
            )
            self.href = ""
            self.parts = []


def links(html: str, base_url: str) -> list[tuple[str, str]]:
    parser = _Links(base_url)
    parser.feed(html)
    return parser.items


class _Anchors(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, str]] = []
        self.href: str | None = None
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self.href = dict(attrs).get("href") or ""
            self.parts = []

    def handle_data(self, data: str) -> None:
        if self.href is not None:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.href is not None:
            self.items.append((" ".join(unescape("".join(self.parts)).split()), self.href))
            self.href = None


def anchors(html: str) -> list[tuple[str, str]]:
    """Every anchor's text and unresolved href, including an empty href."""
    parser = _Anchors()
    parser.feed(html)
    return parser.items


def _requoted(url: str, path: str, query: str, fragment: str) -> str:
    return urlunsplit((*urlsplit(url)[:2], path, query, fragment))


def request_url(url: str) -> str:
    """Quote what a request needs, and keep every existing percent escape."""
    parts = urlsplit(url)
    return _requoted(
        url, quote(parts.path, safe="/%"), quote(parts.query, safe="=&%"), parts.fragment
    )


def normalized_url(url: str) -> str:
    """Decode a reference once, then quote it: one spelling for each address."""
    parts = urlsplit(url)
    return _requoted(
        url,
        quote(unquote(parts.path), safe="/:%"),
        quote(unquote(parts.query), safe="=&:%"),
        quote(unquote(parts.fragment), safe=""),
    )


def roc(year_ad: int) -> int:
    return year_ad - 1911


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
        return max(0.0, seconds) if math.isfinite(seconds) else None
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return max(0.0, (date - datetime.now(UTC)).total_seconds())


class Http:
    def __init__(
        self,
        provider_id: str,
        *,
        ssl_context: ssl.SSLContext | None = None,
        cookies: bool = False,
        min_interval: float = 0.0,
        max_attempts: int = 3,
        user_agent: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        if min_interval < 0 or max_attempts < 1:
            raise ValueError("min_interval must be nonnegative and max_attempts must be positive")
        self.user_agent = (
            user_agent or f"Mozilla/5.0 (compatible; {provider_id.replace('_', '-')}-mirror/1.0)"
        )
        self.ssl_context = ssl_context
        self.headers = dict(headers or {})
        self.min_interval = min_interval
        self.max_attempts = max_attempts
        self._lock = Lock()
        self._next_request = 0.0
        handlers: list[BaseHandler] = [HTTPCookieProcessor(CookieJar())] if cookies else []
        if cookies and ssl_context is not None:
            handlers.append(HTTPSHandler(context=ssl_context))
        self._opener = build_opener(*handlers) if cookies else None

    def _pace(self) -> None:
        with self._lock:
            now = time.monotonic()
            delay = max(0.0, self._next_request - now)
            self._next_request = max(now, self._next_request) + self.min_interval
        if delay:
            time.sleep(delay)

    def _open(self, request: Request, timeout: int) -> HTTPResponse:
        if self._opener is not None:
            return cast(HTTPResponse, self._opener.open(request, timeout=timeout))
        if self.ssl_context is not None:
            return cast(HTTPResponse, urlopen(request, timeout=timeout, context=self.ssl_context))
        return cast(HTTPResponse, urlopen(request, timeout=timeout))

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        timeout: int = 60,
        request_headers: dict[str, str] | None = None,
    ) -> tuple[bytes, Message, int]:
        headers = {**self.headers, "User-Agent": self.user_agent, **(request_headers or {})}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        for attempt in range(self.max_attempts):
            self._pace()
            request = Request(url, data=data, headers=headers, method=method)
            try:
                with self._open(request, timeout) as response:
                    return (
                        response.read() if method != "HEAD" else b"",
                        response.headers,
                        response.status,
                    )
            except HTTPError as error:
                if (
                    error.code not in _RETRY_STATUSES and error.code < 500
                ) or attempt + 1 == self.max_attempts:
                    raise
                delay = retry_after_seconds(
                    error.headers.get("Retry-After") if error.headers else None
                )
                if delay is not None and delay > 120:
                    raise
                error.close()
            except (IncompleteRead, URLError, TimeoutError) as error:
                if attempt + 1 == self.max_attempts:
                    location = urlparse(url)._replace(query="", fragment="").geturl()
                    message = f"{method} {location}: {error}"
                    if isinstance(error, TimeoutError):
                        raise TimeoutError(message) from error
                    # Sync-owned retries and verified-byte fallback handle
                    # network errors, including an exhausted partial body.
                    raise URLError(message) from error
                delay = None
            time.sleep(
                delay if delay is not None else min(30.0, 2**attempt + random.uniform(0, 0.5))
            )
        raise AssertionError("unreachable retry state")

    def get_text(self, url: str, *, encoding: str | None = None) -> str:
        raw, headers, _status = self._request(url)
        return decode_html(raw, headers.get("Content-Type", ""), encoding=encoding)

    def post_form(self, url: str, fields: dict[str, str], *, encoding: str | None = None) -> str:
        data = urlencode(fields).encode("ascii")
        raw, headers, _status = self._request(url, method="POST", data=data)
        if encoding is not None:
            return raw.decode(encoding, "replace")
        content_type = headers.get("Content-Type", "")
        header_match = _HEADER_CHARSET.search(content_type)
        charset = header_match.group(1) if header_match else "utf-8"
        try:
            return raw.decode(charset, "replace")
        except LookupError:
            return raw.decode("utf-8", "replace")

    def head(self, url: str) -> ResponseMetadata:
        _raw, headers, status = self._request(url, method="HEAD")
        length = headers.get("Content-Length")
        return ResponseMetadata(
            url=url,
            status=status,
            content_length=int(length) if length else None,
            content_type=headers.get("Content-Type", ""),
            content_disposition=headers.get("Content-Disposition", ""),
            cache_control=headers.get("Cache-Control", ""),
        )

    def download(
        self,
        url: str,
        *,
        filename_fallback: str = "",
        content_disposition_name: bool = True,
    ) -> DownloadedFile:
        raw, headers, _status = self._request(url, timeout=120)
        name = ""
        if content_disposition_name and (disposition := headers.get("Content-Disposition")):
            message = Message()
            message["Content-Disposition"] = disposition
            name = message.get_filename() or ""
        name = Path(name.replace("\\", "/")).name if name else ""
        if not name:
            name = Path(unquote(urlparse(url).path)).name or filename_fallback
        return DownloadedFile(
            data=raw,
            content_type=headers.get("Content-Type", "application/octet-stream"),
            file_name=name,
        )

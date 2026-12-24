"""File-role meanings shared by CEEC's administered examination archives."""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser


def listing_file_type(label: str, *, alternative_question: bool = False) -> str:
    """Keep covers and scoring instructions separate from answer corrections."""
    if label == "試題內容":
        return "question_alt" if alternative_question else "question"
    if label == "封面":
        return "question_cover"
    if label == "答題卷":
        return "answer_sheet"
    if re.search(r"評分(?:原則|標準|說明)", label):
        return "scoring_guidelines"
    if "答案" in label:
        return "corrected_answer" if "更正" in label or "修正" in label else "answer"
    raise RuntimeError(f"Unrecognized CEEC download role: {label!r}")


def normalize_label(text: str) -> str:
    return " ".join(unescape(text).split())


class ListingTokenParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tokens: list[tuple[str, str, str]] = []
        self._anchor_href = ""
        self._anchor_text_parts: list[str] = []
        self._in_anchor = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        self._in_anchor = True
        self._anchor_href = dict(attrs).get("href", "") or ""
        self._anchor_text_parts = []

    def handle_data(self, data: str) -> None:
        text = normalize_label(data)
        if not text:
            return
        if self._in_anchor:
            self._anchor_text_parts.append(text)
            return
        self.tokens.append(("text", text, ""))

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or not self._in_anchor:
            return
        label = normalize_label(" ".join(self._anchor_text_parts))
        if label:
            self.tokens.append(("link", label, self._anchor_href))
        self._anchor_href = ""
        self._anchor_text_parts = []
        self._in_anchor = False

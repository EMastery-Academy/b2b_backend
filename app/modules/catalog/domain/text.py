"""Legacy HTML → plain text for public B2B payloads.

Course descriptions and `MAS_COU_Info` sections are authored as HTML in the old admin.
The public business page receives text, never raw HTML, so an unsanitised legacy document
cannot inject markup into the page. No third-party dependency: `html.parser` only.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "tbody", "td",
    "tfoot", "th", "thead", "tr", "ul",
})
_IGNORED_TAGS = frozenset({"script", "style"})
_SPACES = re.compile(r"[ \t\u00a0\u200b]+")
_BLANK_LINES = re.compile(r"\n{3,}")

DEFAULT_TEXT_LIMIT = 300
DEFAULT_SECTION_LIMIT = 4_000


class _Extractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _IGNORED_TAGS:
            self._ignored += 1
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _IGNORED_TAGS:
            self._ignored = max(0, self._ignored - 1)
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _clean(value: str, *, keep_lines: bool) -> str:
    lines = [_SPACES.sub(" ", line).strip() for line in value.splitlines()]
    if keep_lines:
        return _BLANK_LINES.sub("\n\n", "\n".join(line for line in lines if line)).strip()
    return " ".join(line for line in lines if line).strip()


def _extract(value: str) -> str:
    parser = _Extractor()
    try:
        parser.feed(value)
        parser.close()
    except Exception:  # noqa: BLE001 - malformed legacy HTML must never break a public read
        return _clean(re.sub(r"<[^>]+>", " ", value), keep_lines=False)
    return parser.text()


def to_text(value: str | None, *, limit: int = DEFAULT_TEXT_LIMIT) -> str | None:
    """One-line text: strips tags/entities, collapses whitespace, caps the length."""
    if not value or not value.strip():
        return None
    cleaned = _clean(_extract(value), keep_lines=False)
    if not cleaned:
        return None
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


def to_section_text(value: str | None, *, limit: int = DEFAULT_SECTION_LIMIT) -> str | None:
    """Multi-paragraph text for a course section; keeps line breaks so lists stay readable."""
    if not value or not value.strip():
        return None
    cleaned = _clean(_extract(value), keep_lines=True)
    if not cleaned:
        return None
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"

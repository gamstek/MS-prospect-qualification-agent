"""Locate article bodies and dated listings in public HTML."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .. import util


VOID_TAGS = frozenset("area base br col embed hr img input link meta param source track wbr".split())
_DECORATIVE_TAGS = frozenset({"aside", "footer", "nav", "noscript", "script", "style", "template"})
_DECORATIVE_ROLES = frozenset({"complementary", "contentinfo", "navigation", "search"})
_CMS_BODIES = ("v_news_content", "trs_editor")
_VSB_BODY_ID = re.compile(r"vsb_content(?:_[0-9]+)?")
_BODY_MARKUP = re.compile(
    r"<(?:article|main)\b|articleBody|role\s*=\s*['\"]?main\b|v_news_content|trs_editor|vsb_content", re.I)
_CONTENT_MARKUP = re.compile(r"<(?:p|table|blockquote|pre|figcaption)\b", re.I)
_CAMPUS_LIST_ROW = re.compile(r"line_u\d+_\d+")
_CAMPUS_ARTICLE_PATH = re.compile(r"/info/\d+/\d+\.html?", re.I)


@dataclass
class _Node:
    tag: str
    start: int
    priority: int
    scope: str
    ignored: bool
    excluded: bool


class _BodyScanner(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=False)
        self.html = html
        self.lines = [0, *(match.end() for match in re.finditer("\n", html))]
        self.stack: list[_Node] = []
        self.bodies: list[tuple[int, int, int, str]] = []
        self.excluded: list[tuple[int, int]] = []
        self.headings: list[tuple[int, int]] = []
        self.tables: list[tuple[int, int]] = []

    def _position(self) -> int:
        row, column = self.getpos()
        return self.lines[row - 1] + column

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in VOID_TAGS:
            return
        fields = dict(attrs)
        role = (fields.get("role") or "").casefold()
        inherited = bool(self.stack and self.stack[-1].ignored)
        excluded = (tag in _DECORATIVE_TAGS or role in _DECORATIVE_ROLES or "hidden" in fields
                    or (fields.get("aria-hidden") or "").casefold() == "true")
        itemprop = (fields.get("itemprop") or "").casefold().split()
        classes = (fields.get("class") or "").casefold().split()
        identifier = (fields.get("id") or "").casefold()
        priority, scope = 0, ""
        if "articlebody" in itemprop:
            priority, scope = 5, "itemprop=articleBody"
        elif cms := next((name for name in _CMS_BODIES if name in classes), ""):
            priority, scope = 4, f"class={cms}"
        elif tag == "div" and _VSB_BODY_ID.fullmatch(identifier):
            priority, scope = 3, f"id={identifier}"
        elif tag == "article":
            priority, scope = 2, "article"
        elif tag == "main" or role == "main":
            priority, scope = 1, "main" if tag == "main" else "role=main"
        self.stack.append(_Node(tag, self._position(), priority, scope, inherited or excluded,
                                excluded and not inherited))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            node = self.stack[index]
            if node.tag != tag:
                continue
            del self.stack[index:]
            end = self.html.find(">", self._position()) + 1
            if node.excluded:
                self.excluded.append((node.start, end))
            if not node.ignored:
                if node.priority:
                    self.bodies.append((node.priority, node.start, end, node.scope))
                if tag == "h1":
                    self.headings.append((node.start, end))
                if tag == "table":
                    self.tables.append((node.start, end))
            return


@dataclass(frozen=True)
class HtmlBody:
    markup: str
    heading: str
    scope: str


def select_html_body(html: str) -> HtmlBody | None:
    """Use a single article container, with the caller retaining the full raw response."""
    if not _BODY_MARKUP.search(html):
        return None
    scanner = _BodyScanner(html)
    try:
        scanner.feed(html)
        scanner.close()
    except (ValueError, AssertionError):
        return None
    if not scanner.bodies:
        return None
    highest = max(body[0] for body in scanner.bodies)
    bodies = [body for body in scanner.bodies if body[0] == highest]
    _, start, end, scope = min(bodies, key=lambda body: (body[1], -body[2]))
    if any(not start <= first < last <= end for _, first, last, _ in bodies):
        return None
    # Keep the generic representation on pages with a separate evidence table.
    if any(last <= start or first >= end for first, last in scanner.tables):
        return None
    parts = []
    cursor = start
    for first, last in sorted(scanner.excluded):
        if cursor <= first < last <= end:
            parts.append(html[cursor:first])
            cursor = last
    parts.append(html[cursor:end])
    markup = "\n".join(parts)
    if highest <= 2 and not _CONTENT_MARKUP.search(markup):
        return None
    headings = [html[first:last] for first, last in scanner.headings if start <= first < last <= end]
    return HtmlBody(markup, headings[0] if len(headings) == 1 else "", scope)


class _CampusIndex(HTMLParser):
    """Read dated rows from the campus CMS list component."""

    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.origin = urlsplit(page_url)
        self.entries: dict[str, dict[str, str]] = {}
        self.in_row = False
        self.in_link = False
        self.href = ""
        self.label: list[str] = []
        self.row_text: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "li":
            self.in_row = bool(_CAMPUS_LIST_ROW.fullmatch(dict(attrs).get("id") or ""))
            self.in_link = False
            self.href = ""
            self.label.clear()
            self.row_text.clear()
        elif tag == "a" and self.in_row:
            self.href = dict(attrs).get("href") or ""
            self.in_link = True

    def handle_data(self, data: str) -> None:
        if self.in_row:
            (self.label if self.in_link else self.row_text).append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self.in_link = False
        if tag != "li" or not self.in_row:
            return
        self.in_row = False
        date_text = util.norm_text("".join(self.row_text))
        title = util.redact_pii(util.norm_text("".join(self.label)))
        if not title or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_text):
            return
        date = util.iso_date(date_text)
        try:
            url = urljoin(self.page_url, self.href)
            parts = urlsplit(url)
        except ValueError:
            return
        if (date and self.href and (parts.scheme, parts.netloc) == (self.origin.scheme, self.origin.netloc)
                and _CAMPUS_ARTICLE_PATH.fullmatch(parts.path) and not (parts.query or parts.fragment)):
            self.entries.setdefault(url, {"title": title, "url": url, "publish_date": date})


def select_html_index(html: str, page_url: str) -> list[dict[str, str]]:
    if "line_u" not in html:
        return []
    parser = _CampusIndex(page_url)
    parser.feed(html)
    parser.close()
    return list(parser.entries.values())

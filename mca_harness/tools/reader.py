"""原件读取：HTML 正文抽取、JSON/文本/PDF 处理、离线夹具读取。

契约见 ``docs/CONTRACTS.md`` §4.5 与 §8：

* HTML 用标准库 ``html.parser`` 抽取段落及显式公开日，JSON 直接序列化，纯文本原样。
  原件按正文内容定址；发现来源 S29 的读取等级由取得的官方正文决定。
* PDF 在同一份下载内容上尝试本地解析器，保留真实页码。若正文仍不可用，保留
  ``metadata`` 层级及补证动作。
* 本模块也提供离线公共事件夹具（``fixtures/public_events/<event_id>/``）的
  读取与 ``DocumentVersion``/``ObservationItem`` 构造，供 ``connectors/offline.py``
  与 ``DocumentReader`` 的 ``fixture_id`` 分支复用。

离线模式下 ``DocumentReader`` 不访问网络：url 读取返回 blocked(``OFFLINE_ONLY``)，
只允许夹具与账本内已登记原件。
"""

from __future__ import annotations

import gzip
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urljoin, urlsplit

from .. import util
from ..domain import AccessLevel, DocType, DocumentVersion, ObsStatus, ObservationItem
from .annual_project_rows import (construction_budget_rows, construction_progress_row,
                                  has_construction_balance_continuation, has_construction_budget_continuation,
                                  is_construction_balance_page, is_construction_budget_page)
from .html_body import select_html_body, select_html_index
from .base import (
    ConnectorContext,
    HttpRequest,
    ReadRequest,
    ToolDocument,
    ToolResult,
    TransportError,
    blocked_result,
    build_document,
    build_item,
    classify_http_status,
    declared_access_level,
    empty_result,
    fingerprint_text,
    html_headers,
    make_result,
    per_source_statuses,
    source_status,
    urllib_transport,
)
from .procurement_attachments import (
    GD_ATTACHMENT_HOST, MAX_ATTACHMENT_BYTES, attachment_host_allowed, gd_precheck_url,
    html_procurement_attachments,
)
from .legacy_word import OLE_SIGNATURE, extract_legacy_word_text

DEFAULT_FIXTURE_DIRNAME = "public_events"
MAX_PUBLIC_DOCUMENT_BYTES = 32 * 1024 * 1024

_CHALLENGE_MARKERS = (
    "captcha",
    "人机验证",
    "验证码",
    "安全验证",
    "cf-challenge",
    "just a moment",
    "checking your browser",
    "enable javascript and cookies",
    "access denied",
    "request blocked",
)

_MISSING_PAGE_TITLES = {"error", "404", "404 not found", "page not found", "页面不存在", "页面未找到"}
_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_PROCUREMENT_EXCERPTS = (
    ("金额", (re.compile(r"(?:预算金额|最高投标限价|招标控制价)[^\n。；]{0,35}"
                          r"(?:[¥￥]|人民币)?\s*\d[\d,. ]*(?:万)?元"),)),
    ("供货范围与运行要求", (re.compile(r"(?:设备供应|供货范围)[:：].{3,100}(?:设备|仪器|仪表|系统|模块)"),
                       re.compile(r"工艺测点|样品(?:制备|交接)|维护检修|接口协议|试运行要求|设备清单|货物需求"))),
    ("技术规格", (re.compile(r"量程.{0,24}(?:精度|重复性)|性能参数[:：].{2,40}(?:量程|测量|检测)"),
              re.compile(r"(?:测量范围|检测范围|技术参数|技术指标|规格型号|防护等级)"
                         r"[^\n]{0,30}(?:\d|±|≥|≤|Pa|ppm)", re.I))),
)


# --------------------------------------------------------------------------- #
# HTML extraction
# --------------------------------------------------------------------------- #
class _HtmlTextExtractor(HTMLParser):
    """抽取 HTML 正文：跳过脚本/样式，块级标签断行，保留 <title>。"""

    SKIP_TAGS = frozenset(
        {"script", "style", "noscript", "template", "svg", "iframe", "object", "head"}
    )
    BLOCK_TAGS = frozenset(
        {
            "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ul", "ol", "dl", "dt", "dd",
            "td", "th", "tr", "table", "caption", "blockquote", "pre", "section", "article",
            "main", "header", "footer", "nav", "figure", "figcaption", "form", "hr", "address",
            "body", "html",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.lines: list[str] = []
        self.publish_dates: set[str] = set()
        self.project_rows: list[dict[str, str]] = []
        self._table_rows: list[list[list[str]]] = []
        self._open_rows: list[list[str] | None] = []
        self._cell_starts: list[int | None] = []
        self._buffer: list[str] = []
        self._skip_depth = 0
        self._in_head = False
        self._in_title = False

    # -- HTMLParser hooks ------------------------------------------------- #
    def handle_starttag(self, tag: str, attrs) -> None:
        name = tag.lower()
        if name == "title":
            self._in_title = True
            return
        if name == "head":
            self._in_head = True
            return
        if name in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if name in {"meta", "time"} and not self._skip_depth:
            fields = dict(attrs)
            markers = {str(fields.get(key) or "").lower() for key in ("property", "name", "itemprop")}
            if markers & {"article:published_time", "datepublished", "pubdate", "publishdate", "publish_date",
                          "citation_date", "citation_publication_date", "prism.publicationdate"}:
                value = fields.get("content" if name == "meta" else "datetime") or ""
                if re.match(r"^\d{4}[-年./]\d{1,2}[-月./]\d{1,2}(?!\d)", value.strip()):
                    published = util.iso_date(value)
                    if published:
                        self.publish_dates.add(published)
        if name in self.BLOCK_TAGS or name == "br":
            self._flush()
        if not self._skip_depth:
            if name == "table":
                self._table_rows.append([])
                self._open_rows.append(None)
                self._cell_starts.append(None)
            elif name == "tr" and self._table_rows:
                self._open_rows[-1] = []
            elif name in {"td", "th"} and self._table_rows:
                self._cell_starts[-1] = len(self.lines)

    def handle_startendtag(self, tag: str, attrs) -> None:
        name = tag.lower()
        if name == "meta":
            self.handle_starttag(name, attrs)
        if name == "br" or name in self.BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name == "title":
            self._in_title = False
            return
        if name == "head":
            self._in_head = False
            return
        if name in self.SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if name in self.BLOCK_TAGS:
            self._flush()
        if not self._skip_depth and self._table_rows:
            row = self._open_rows[-1]
            cell_start = self._cell_starts[-1]
            if name in {"td", "th"} and row is not None and cell_start is not None:
                row.append(" ".join(self.lines[cell_start:]))
                self._cell_starts[-1] = None
            elif name == "tr" and row is not None:
                self._table_rows[-1].append(row)
                self._open_rows[-1] = None
                self._cell_starts[-1] = None
            elif name == "table":
                self._open_rows.pop()
                self._cell_starts.pop()
                self.project_rows.extend(_project_table_rows(self._table_rows.pop()))

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth or self._in_head:
            return
        if data:
            self._buffer.append(data)

    # -- result ----------------------------------------------------------- #
    def _flush(self) -> None:
        if not self._buffer:
            return
        text = util.norm_text("".join(self._buffer))
        self._buffer.clear()
        if text and not _looks_like_code_fragment(text):
            self.lines.append(text)

    def result(self) -> tuple[str, str]:
        self._flush()
        title = util.norm_text(" ".join(self.title_parts))
        text = "\n".join(self.lines)
        return title, util.norm_text(text) if "\n" not in text else _clean_multiline(text)


_CODE_CALL = re.compile(r"[A-Za-z_][\w.]*\([^)]{0,40}\)(?:true|false|null|;|\s*=)")
_CODE_ASSIGN = re.compile(r"^[!~]?\s*[A-Za-z_$][\w.$]*\s*(?:\(\)|[=:{])")


def _looks_like_code_fragment(text: str) -> bool:
    """Drop leaked CMS/JS template expressions in ``<body>`` regardless of vendor."""
    if not text or util.has_cjk(text) or len(text) > 160:
        return False
    if _CODE_CALL.search(text):
        return True
    if _CODE_ASSIGN.search(text) and ("{" in text or "}" in text or ";" in text or "()" in text):
        return True
    return False


def _clean_multiline(text: str) -> str:
    lines = [util.norm_text(line) for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line)


def html_to_text(html: str) -> tuple[str, str]:
    """返回 ``(title, text)``；解析失败时退化为去脚本后的原始文本。"""
    title, text, _dates, _projects = _html_details(html)
    return title, text


def _project_table_rows(rows: list[list[str]]) -> list[dict[str, str]]:
    headings = {
        "title": {"项目名称", "课题名称", "项目题目"},
        "leader": {"负责人", "项目负责人", "课题负责人", "主持人"},
        "number": {"编号", "项目编号", "课题编号", "项目号", "课题号", "批准号", "批准编号", "立项编号", "资助编号"},
        "year": {"年份", "获批年份", "立项年度", "批准年度"},
        "program": {"项目类别", "资助类别", "计划类别"},
        "institution": {"项目承担单位", "课题承担单位", "承担单位", "依托单位"},
        "period": {"课题实施周期", "项目实施周期", "执行期限", "起止年月"},
    }
    funding_column = re.compile(
        r"(?:市财政经费|财政经费|批准经费|项目经费|批准金额|资助金额|资助经费)"
        r"(?:\((万元|亿元|元)\)|[/／](万元|亿元|元))"
    )
    for index, header in enumerate(rows):
        normalized_header = [util.norm_for_match(cell) for cell in header]
        positions = {field: [col for col, cell in enumerate(normalized_header) if cell in labels]
                     for field, labels in headings.items()}
        columns = {field: hits[0] for field, hits in positions.items() if len(hits) == 1}
        funds = [(col, money[1] or money[2]) for col, cell in enumerate(normalized_header)
                 if (money := funding_column.fullmatch(cell))]
        if len(funds) == 1:
            columns["funding"], funding_unit = funds[0]
        if "课题名称" in normalized_header and normalized_header.count("课题名称") == 1:
            columns["title"] = normalized_header.index("课题名称")
        if {"title", "leader"}.issubset(columns):
            matches = []
            for line_number, row in enumerate(rows[index + 1:], start=1):
                if len(row) != len(header):
                    continue
                fields = {field: row[col] for field, col in columns.items()}
                if "funding" in fields:
                    fields.update(funding_unit=funding_unit, funding_header=header[columns["funding"]])
                if "institution" in fields and ("number" in fields or {"funding", "period"}.issubset(fields)):
                    fields["quote"] = " ".join(cell for cell in row if cell)
                    fields["locator"] = f"立项清单数据第 {line_number} 行"
                matches.append(fields)
            return matches
    return []


def _html_details(html: str) -> tuple[str, str, set[str], list[dict[str, str]]]:
    parser = _HtmlTextExtractor()
    try:
        parser.feed(html or "")
        parser.close()
        title, text = parser.result()
        return title, text, parser.publish_dates | _visible_publish_dates(text), parser.project_rows
    except Exception:  # pragma: no cover - html.parser is lenient; defensive
        title_match = re.search(r"<title[^>]*>(.*?)</title>", html or "", flags=re.I | re.S)
        title = util.norm_text(re.sub(r"<[^>]+>", "", title_match.group(1))) if title_match else ""
        cleaned = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html or "")
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        return title, util.norm_text(cleaned), set(), []


def _visible_publish_dates(text: str) -> set[str]:
    pattern = r"(?:发布|公开)(?:日期|时间)\s*[:：]?\s*(\d{4}[-年./]\d{1,2}[-月./]\d{1,2})(?!\d)"
    return {date for value in re.findall(pattern, text) if (date := util.iso_date(value))}


def _archive_publication_date(url: str, kind: str) -> str | None:
    parts = urlsplit(url)
    host, path = parts.hostname, parts.path
    if parts.scheme != "https" or parts.username is not None:
        return None
    if kind == "pdf" and host == "static.cninfo.com.cn":
        match = re.fullmatch(r"/finalpage/(\d{4})-(\d{2})-(\d{2})/\d+\.pdf", path, re.I)
    elif kind == "pdf" and host == "static.sse.com.cn":
        match = (re.fullmatch(r"/stock/disclosure/announcement/c/(\d{4})(\d{2})/\d{6}_\1\2(\d{2})_[A-Za-z0-9]+\.pdf", path, re.I)
                 or re.fullmatch(r"/disclosure/listedinfo/announcement/c/new/(\d{4})-(\d{2})-(\d{2})/\d{6}_\1\2\3_[A-Za-z0-9]+\.pdf", path, re.I))
    elif kind == "pdf" and host == "dataclouds.cninfo.com.cn":
        match = re.fullmatch(r"/shgonggao/(\d{4})/\1-(\d{2})-(\d{2})/[a-f0-9]+\.pdf", path, re.I)
    elif kind == "html" and host in {"www.nsrl.ustc.edu.cn", "hfsc.ustc.edu.cn"}:
        match = re.fullmatch(r"/(?:_t\d+/)?(\d{4})/(\d{2})(\d{2})/c\d+a\d+/page\.htm", path)
    elif kind == "html" and host in {"iop.cas.cn", "www.iop.cas.cn", "casad.cas.cn"}:
        match = re.search(r"/(\d{4})(\d{2})/t\1\2(\d{2})_\d+\.html$", path)
    elif kind == "html" and host in {"chinamine-safety.gov.cn", "www.chinamine-safety.gov.cn"}:
        match = re.search(r"/(\d{4})(\d{2})/t\1\2(\d{2})_\d+\.shtml$", path)
    else:
        return None
    return util.iso_date("-".join(match.groups())) if match else None


def _publisher_page_dates(url: str, body: bytes, content_type: str) -> set[str]:
    parts = urlsplit(url)
    if parts.scheme != "https":
        return set()
    domain = util.domain_of(url)
    if domain == "nonfemet.com" and re.fullmatch(r"/info/\d+/?", parts.path):
        pattern = r'''(?is)<span\b[^>]*\bclass=["']datetime["'][^>]*>(.*?)</span\s*>'''
    elif domain == "chengezhao.com" and re.fullmatch(r"/cms/post/[0-9a-f]/[0-9a-f]/[0-9a-f]{5,32}/", parts.path):
        pattern = (r'''(?is)<div\b[^>]*\bclass=["']cez-business-details-main__middle-header["'][^>]*>'''
                   r"\s*<h1\b[^>]*>[^<]*</h1>\s*<p\b[^>]*>\s*<span\b[^>]*>(.*?)</span\s*>")
    else:
        return set()
    html = decode_body(body, content_type)
    spans = re.findall(pattern, html)
    dates = {strip_markup(span) for span in spans}
    return {date for date in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) and util.iso_date(date)}


def _annual_report_excerpt(text: str, pages: list[list[int]], limit: int) -> tuple[str, list[list[int]], list[int]]:
    """Retain scoped disclosure sections and preserve their original page numbers."""
    budget_page = next((i for i, (start, end) in enumerate(pages)
                        if is_construction_budget_page(text[start:end])), None)
    budget_pages = [budget_page] if budget_page is not None else []
    if budget_page is not None and budget_page + 1 < len(pages):
        budget_start, budget_end = pages[budget_page]
        start, end = pages[budget_page + 1]
        continuation = text[start:end]
        normalized = util.norm_for_match(continuation)
        if (("资金来源" in normalized and "工程进度" in normalized)
                or has_construction_budget_continuation(continuation, previous_page=text[budget_start:budget_end])):
            budget_pages.append(budget_page + 1)
    balance_pages = []
    for i, (start, end) in enumerate(pages):
        current = text[start:end]
        if not is_construction_balance_page(current):
            continue
        balance_pages = [i]
        if i + 1 < len(pages):
            start, end = pages[i + 1]
            if has_construction_balance_continuation(current, text[start:end]):
                balance_pages.append(i + 1)
        if sum(pages[i][1] - pages[i][0] + 1 for i in balance_pages if i not in budget_pages) > min(limit // 6, 3000):
            balance_pages.clear()
        break
    sections = (
        ("主要研发项目名称", "项目进展"),
        ("主要经营情况如下", "研发创新"),
        ("项目可行性发生重大变化", "募集资金", "实施主体"),
        ("变更后的项目", "募集资金", "项目可行性"),
        ("营业收入和营业成本", "主营业务", "其他业务", "合计"),
        ("主要会计数据", "营业收入", "净利润"),
        ("合并利润表", "单位:元"),
        ("母公司利润表", "单位:元"),
    )
    section_pages = {}
    for index, (start, end) in enumerate(pages):
        page = util.norm_for_match(text[start:end])
        for markers in sections:
            if markers not in section_pages and all(marker in page for marker in markers):
                section_pages[markers] = index
    reserved = 0
    excerpts: list[tuple[int, str]] = []
    financial_pages = list(dict.fromkeys(section_pages.values()))
    for heading in ("合并利润表", "母公司利润表"):
        statement_page = section_pages.get((heading, "单位:元"))
        if statement_page is not None and statement_page + 1 < len(pages):
            start, end = pages[statement_page + 1]
            next_page = util.norm_for_match(text[start:end])
            if "营业收入" in next_page and "营业成本" in next_page:
                financial_pages.append(statement_page + 1)
    budget_allowance = min(limit // 5, 4000)
    for group, allowance in ((budget_pages, budget_allowance),
                             (balance_pages, budget_allowance + min(limit // 6, 3000)),
                             (financial_pages, limit // 2)):
        for i in group:
            start, end = pages[i]
            if (reserved + end - start + 1 > allowance or end <= limit // 2
                    or any(page == i for page, _ in excerpts)):
                continue
            reserved += end - start + 1
            excerpts.append((i, text[start:end]))
    if not excerpts:
        return text[:limit], pages, [i + 1 for i in budget_pages if pages[i][1] <= limit]
    prefix = min(limit - reserved, min(pages[i][0] for i, _ in excerpts))
    kept = [text[:prefix]]
    mapped = [[start, min(prefix, end)] if start < prefix else [0, 0]
              for start, end in pages]
    offset = prefix
    for i, part in sorted(excerpts):
        offset += 1
        mapped[i] = [offset, offset + len(part)]
        kept.append(part)
        offset += len(part)
    return "\n".join(kept), mapped, [i + 1 for i in budget_pages
                                   if mapped[i][1] - mapped[i][0] == pages[i][1] - pages[i][0]]


def _project_pdf_excerpt(text: str, pages: list[list[int]], limit: int, scope: dict) -> tuple[str, list[list[int]]]:
    from .connectors.project_trace import project_in

    def relevance(index):
        start, end = pages[index]
        page = text[start:end]
        if not project_in(page, scope):
            return 0
        return 1 + len(set(re.findall(r"验收|结项|实施主体|建设地点|预算|检测设备|采购|截止|调试|可使用状态", page)))

    chosen = {0} if pages else set()
    used = pages[0][1] if pages else 0
    if scope.get("kind") in {"budget", "declared"} and (row := construction_progress_row(text, pages, scope.get("title", ""))):
        progression = {row["page"] - 1}
        if row["continuation_quote"]:
            progression.add(row["page"])
        additional = sum(pages[i][1] - pages[i][0] + 1 for i in progression - chosen)
        if used + additional <= limit:
            chosen.update(progression)
            used += additional
    scores = {index: score for index in range(len(pages)) if (score := relevance(index))}
    if not scores and len(chosen) <= 1:
        return text[:limit], pages
    for index in sorted(scores, key=lambda i: (-scores[i], i)):
        start, end = pages[index]
        if index not in chosen and used + end - start + 1 <= limit:
            chosen.add(index)
            used += end - start + 1
    mapped = [[0, 0] for _ in pages]
    pieces = []
    offset = 0
    for index in sorted(chosen):
        start, end = pages[index]
        part = text[start:end][:limit - offset]
        if not part:
            continue
        mapped[index] = [offset, offset + len(part)]
        offset += len(part) + 1
        pieces.append(part)
    return "\n".join(pieces), mapped


def strip_markup(text: str) -> str:
    """把 JATS/HTML 摘要片段转成纯文本（Crossref 等字段用）。"""
    if not text or "<" not in text:
        return util.norm_text(text or "")
    _title, body = html_to_text(text)
    return body or util.norm_text(re.sub(r"<[^>]+>", " ", text))


def looks_like_challenge(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _CHALLENGE_MARKERS)


def decode_body(body: bytes, content_type: str = "") -> str:
    """按 charset 解码；缺失时先 UTF-8 再 GB18030 兜底。"""
    if not body:
        return ""
    charset = ""
    match = re.search(r"charset=([\w\-]+)", content_type or "", flags=re.I)
    if match:
        charset = match.group(1).strip().lower()
    candidates = [charset] if charset else []
    candidates.extend(["utf-8", "gb18030"])
    for encoding in candidates:
        if not encoding:
            continue
        try:
            return body.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return body.decode("utf-8", errors="replace")


def _public_document_body(body: bytes) -> bytes:
    if len(body) > MAX_PUBLIC_DOCUMENT_BYTES:
        raise ValueError("公开原件超过读取大小上限")
    if body.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
            body = stream.read(MAX_PUBLIC_DOCUMENT_BYTES + 1)
        if len(body) > MAX_PUBLIC_DOCUMENT_BYTES:
            raise ValueError("公开原件解压后超过读取大小上限")
    return body


def extract_document_text(body: bytes, content_type: str = "",
                          expected_type: str = "html") -> dict:
    """从响应体抽取正文，返回 ``{title, text, kind, locator_kind, note}``。"""
    if expected_type == DocType.FACILITY_NOTICE.value:
        if body.startswith(b"PK\x03\x04"):
            office = extract_word_document(body, "docx") or _extract_lab_workbook(body)
            text = str(office.get("text") or "")
            return {"title": "", "kind": "office", "text": text,
                    "locator_kind": office.get("locator_kind", "paragraph"),
                    "publication_dates": _visible_publish_dates(text), "note": office.get("note", "公开 Office 文件")}
        if body.startswith(OLE_SIGNATURE):
            office = extract_word_document(body, "doc")
            text = str(office.get("text") or "")
            return {"title": "", "kind": "office", "text": text,
                    "locator_kind": office.get("locator_kind", "paragraph"),
                    "publication_dates": _visible_publish_dates(text), "note": office.get("note", "旧版 Office 文件")}
    is_pdf = body.lstrip().startswith(b"%PDF-")
    kind = "pdf" if is_pdf else _kind_of(content_type, expected_type)
    if kind == "pdf":
        extraction: dict[str, Any] = {}
        pages = _extract_pdf_pages(body, diagnostics=extraction)
        if pages is None:
            status = extraction.get("status", "failed")
            return {
                "title": "",
                "text": "",
                "kind": "pdf",
                "locator_kind": "page",
                "note": _PDF_FAILURE_NOTES[status],
                "pdf_extraction": extraction or {
                    "status": status, "attempted": [], "recovery_action": "seek_official_text_copy",
                },
            }
        parts, page_ranges, offset = [], [], 0
        for page in pages:
            page_text = util.redact_pii(_clean_multiline(page))
            if page_text and parts:
                offset += 1  # newline between retained page texts
            end = offset + len(page_text)
            page_ranges.append([offset, end])
            if page_text:
                parts.append(page_text)
            offset = end
        text = "\n".join(parts)
        dates = _visible_publish_dates(text)
        parser = extraction.get("parser")
        note = f"PDF 正文由备选解析器 {parser} 提取" if parser and parser != "pypdf" else ""
        return {"title": "", "text": text, "kind": "pdf", "locator_kind": "page", "note": note,
                "pdf_page_ranges": page_ranges if is_pdf else [],
                "pdf_extraction": extraction,
                "publication_dates": dates,
                "publish_date": next(iter(dates)) if len(dates) == 1 else None}
    if kind == "json":
        raw = decode_body(body, content_type)
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise TransportError(f"invalid JSON body: {exc}") from exc
        return {
            "title": "",
            "text": json.dumps(parsed, ensure_ascii=False, indent=2),
            "kind": "json",
            "locator_kind": "none",
            "note": "",
        }
    if kind == "text":
        raw = decode_body(body, content_type)
        return {"title": "", "text": util.norm_text(raw), "kind": "text",
                "locator_kind": "paragraph", "note": ""}
    if kind == "binary":
        return {"title": "", "text": "", "kind": "binary", "locator_kind": "none",
                "note": "二进制内容未抽取正文"}
    title, text, dates, project_rows = _html_details(decode_body(body, content_type))
    return {"title": title, "text": text, "kind": "html", "locator_kind": "paragraph",
            "note": "", "publication_dates": dates, "project_rows": project_rows,
            "publish_date": next(iter(dates)) if len(dates) == 1 else None}


def _kind_of(content_type: str, expected_type: str) -> str:
    content_type = (content_type or "").lower()
    expected = (expected_type or "").lower()
    if "pdf" in content_type or expected in {"pdf"}:
        return "pdf"
    if "json" in content_type or expected in {"json", "api"}:
        return "json"
    if content_type.startswith("text/") and "html" not in content_type:
        return "text"
    if expected in {"text", "txt", "plain"}:
        return "text"
    if expected in {"html", "htm", "web", "page", "news", ""}:
        return "html"
    if expected in {"binary", "bytes"}:
        return "binary"
    return "html"


_PDF_FAILURE_NOTES = {
    "parser_unavailable": "PDF 正文未抽取。可安装本地 pypdf、PyMuPDF 或 Poppler pdftotext 后处理",
    "no_text": "PDF 解析后无可定位文本。待核对扫描页或寻找官方文本版",
    "failed": "本地 PDF 解析失败。待核对文件或寻找官方文本版",
}
_PDF_RECOVERY_ACTIONS = {
    "parser_unavailable": "install_local_pdf_parser",
    "no_text": "review_image_pdf_or_seek_official_text_copy",
    "failed": "seek_official_text_copy",
}


def extract_pdf_text(data: bytes) -> str | None:
    """抽取本地 PDF 文字，所有可用解析器均无正文时返回 None。"""
    pages = _extract_pdf_pages(data)
    return None if pages is None else "\n".join(pages)


def _read_pypdf_pages(data: bytes) -> list[str]:
    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(io.BytesIO(data))
    return [page.extract_text() or "" for page in reader.pages]


def _construction_balance_layout(data: bytes, text: str, ranges: list[list[int]]) -> dict[str, str]:
    """Keep positional text only for a retained, named construction balance table."""
    selected = [i for i, (start, end) in enumerate(ranges) if is_construction_balance_page(text[start:end])][:2]
    if not selected:
        return {}
    try:
        from pypdf import PdfReader  # type: ignore
        from pypdf.errors import PdfReadError  # type: ignore
    except ImportError:
        return {}

    try:
        reader = PdfReader(io.BytesIO(data))
        retained = {}
        for i in selected:
            body = reader.pages[i].extract_text(extraction_mode="layout", layout_mode_space_vertically=False)
            lines = body.splitlines()
            for index, line in enumerate(lines):
                if "在建工程情况" in util.norm_for_match(line):
                    retained[str(i + 1)] = util.redact_pii("\n".join(lines[index:index + 52]))
                    break
        return retained
    except (PdfReadError, TypeError, ValueError, IndexError, OSError):
        return {}


def _read_pymupdf_pages(data: bytes) -> list[str]:
    import pymupdf  # type: ignore

    with pymupdf.open(stream=data, filetype="pdf") as document:
        return [page.get_text(sort=True) for page in document]


def _read_poppler_pages(executable: str, data: bytes) -> list[str]:
    result = subprocess.run(
        [executable, "-enc", "UTF-8", "-eol", "unix", "-layout", "-", "-"],
        input=data, capture_output=True, check=True, timeout=45,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # Poppler uses one form feed per physical page, including blank pages.
    return result.stdout.decode("utf-8").removesuffix("\f").split("\f")


def _pdf_extractors() -> list[tuple[str, Callable[[bytes], list[str]]]]:
    extractors = []
    if importlib.util.find_spec("pypdf") is not None:
        extractors.append(("pypdf", _read_pypdf_pages))
    if importlib.util.find_spec("pymupdf") is not None:
        extractors.append(("pymupdf", _read_pymupdf_pages))
    if executable := shutil.which("pdftotext"):
        extractors.append(("pdftotext", lambda body: _read_poppler_pages(executable, body)))
    return extractors


def pdf_parser_available() -> bool:
    """是否发现本地 PDF 解析器，供账本回放判断运行环境是否变化。"""
    return bool(_pdf_extractors())


def _extract_pdf_pages(data: bytes, *, diagnostics: dict[str, Any] | None = None) -> list[str] | None:
    """解析器只处理已取得的字节，保留空白页以维持引文页码。"""
    extractors = _pdf_extractors()

    attempted = []
    status = "parser_unavailable" if data and not extractors else "failed"
    for parser, extract in extractors if data else ():
        try:
            pages = extract(data)
        except Exception:  # Optional parsers use different exception classes for invalid PDFs.
            attempted.append({"parser": parser, "status": "failed"})
            continue
        if any(_clean_multiline(page) for page in pages):
            attempted.append({"parser": parser, "status": "parsed"})
            if diagnostics is not None:
                diagnostics.update(status="parsed", parser=parser, attempted=attempted, page_count=len(pages))
            return pages
        status = "no_text"
        attempted.append({"parser": parser, "status": status})

    if diagnostics is not None:
        diagnostics.update(status=status, attempted=attempted, recovery_action=_PDF_RECOVERY_ACTIONS[status])
    return None


def extract_word_document(body: bytes, kind: str) -> dict:
    """Parse a bounded Word document without running Office or opening external links."""
    if kind == "docx" and body.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                xml = archive.getinfo("word/document.xml")
                if xml.file_size > MAX_ATTACHMENT_BYTES:
                    return {}
                document = ET.fromstring(archive.read(xml))
                rows = ("".join(node.text or "" for node in paragraph.iter(_WORD_NS + "t"))
                        for paragraph in document.iter(_WORD_NS + "p"))
                return {"text": _clean_multiline("\n".join(rows)), "locator_kind": "paragraph"}
        except (KeyError, ValueError, zipfile.BadZipFile, ET.ParseError):
            return {}
    if kind == "doc" and body.startswith(OLE_SIGNATURE):
        if text := _clean_multiline(extract_legacy_word_text(body)):
            return {"text": text, "locator_kind": "paragraph"}
        return {"text": "", "note": "旧版 OLE Word 采购文件未抽取正文，保留正式附件挂载记录"}
    return {}


def _extract_procurement_attachment(body: bytes, kind: str) -> dict:
    if kind == "pdf" and body.lstrip().startswith(b"%PDF-"):
        return extract_document_text(body, "application/pdf", "pdf")
    return extract_word_document(body, kind)


def _procurement_excerpt_ranges(text: str) -> list[dict[str, str | int]]:
    excerpts = []
    for label, patterns in _PROCUREMENT_EXCERPTS:
        for pattern in patterns:
            if match := pattern.search(text):
                start, end = max(0, match.start() - 100), min(len(text), match.end() + 430)
                excerpts.append({"label": label, "start": start, "end": end})
                break
    return excerpts


def _extract_lab_workbook(body: bytes) -> dict:
    """Read bounded cached cell values for published lab forms and registers."""
    try:
        from openpyxl import load_workbook

        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            if ("xl/workbook.xml" not in archive.namelist()
                    or sum(info.file_size for info in archive.infolist()) > MAX_ATTACHMENT_BYTES):
                return {}
        workbook = load_workbook(io.BytesIO(body), read_only=True, data_only=True, keep_links=False)
        try:
            rows = []
            for sheet in workbook.worksheets[:3]:
                rows.append(f"【工作表：{sheet.title}】")
                for row_index, cells in enumerate(sheet.iter_rows(max_row=100, max_col=24, values_only=True), 1):
                    values = [str(value) if value is not None else "" for value in cells]
                    if any(values):
                        rows.append(f"第 {row_index} 行 | " + " | ".join(values).rstrip(" |"))
            return {"text": "\n".join(rows), "locator_kind": "paragraph", "note": "已读工作表显示值"}
        finally:
            workbook.close()
    except (ImportError, OSError, ValueError, TypeError, KeyError, ET.ParseError, zipfile.BadZipFile):
        return {}


def expected_doc_type(expected_type: str, url: str = "") -> DocType:
    value = (expected_type or "").lower()
    if value in {"paper", "pdf", "article"}:
        return DocType.PAPER
    if value in {"procurement", "notice"}:
        return DocType.PROCUREMENT_NOTICE
    if value == "news":
        return DocType.NEWS
    if value == "annual_report":
        return DocType.ANNUAL_REPORT
    if value == DocType.FACILITY_NOTICE.value:
        return DocType.FACILITY_NOTICE
    if value == DocType.PROJECT_RECORD.value:
        return DocType.PROJECT_RECORD
    if "paper" in (url or "").lower():
        return DocType.PAPER
    return DocType.OTHER


# --------------------------------------------------------------------------- #
# offline fixture helpers (fixtures/public_events/<event_id>/)
# --------------------------------------------------------------------------- #
class FixtureError(ValueError):
    """夹具缺失或格式错误。"""


def default_fixture_root() -> Path:
    """离线夹具根目录：默认 ``<repo>/fixtures/public_events``。

    可用环境变量 ``MCA_FIXTURES_DIR`` 覆盖（Lead 的公共记录与各任务自建夹具均可）。
    """
    override = os.environ.get("MCA_FIXTURES_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "fixtures" / DEFAULT_FIXTURE_DIRNAME


def resolve_fixture_root(root: str | Path | None) -> Path:
    return Path(root) if root else default_fixture_root()


def iter_event_dirs(root: str | Path | None = None) -> list[Path]:
    """返回包含 ``meta.json`` 的事件目录（按目录名排序，确定性）。"""
    base = resolve_fixture_root(root)
    if not base.is_dir():
        return []
    return sorted(
        (p for p in base.iterdir() if p.is_dir() and (p / "meta.json").is_file()),
        key=lambda p: p.name,
    )


def load_event(event_dir: str | Path) -> dict:
    """读取一个事件夹具：``{event_id, meta, text, claims, dir}``。"""
    directory = Path(event_dir)
    meta_path = directory / "meta.json"
    if not meta_path.is_file():
        raise FixtureError(f"meta.json missing in fixture: {directory}")
    try:
        meta = util.load_json(meta_path)
    except (OSError, ValueError) as exc:
        raise FixtureError(f"invalid meta.json in {directory}: {exc}") from exc
    if not isinstance(meta, Mapping):
        raise FixtureError(f"meta.json must be an object: {directory}")
    meta = dict(meta)
    text_file = str(meta.get("text_file") or "text.txt")
    text_path = directory / text_file
    text = util.load_text(text_path) if text_path.is_file() else ""
    claims: list[dict] = []
    inline_claims = meta.get("claims")
    if isinstance(inline_claims, list):
        claims = [dict(c) for c in inline_claims if isinstance(c, Mapping)]
    claims_file = str(meta.get("claims_file") or "claims.json")
    claims_path = directory / claims_file
    if claims_path.is_file():
        try:
            loaded = util.load_json(claims_path)
        except (OSError, ValueError) as exc:
            raise FixtureError(f"invalid claims file in {directory}: {exc}") from exc
        if isinstance(loaded, list):
            claims = [dict(c) for c in loaded if isinstance(c, Mapping)]
        elif isinstance(loaded, Mapping):
            nested = loaded.get("claims")
            if isinstance(nested, list):
                claims = [dict(c) for c in nested if isinstance(c, Mapping)]
            elif nested is not None:
                raise FixtureError(f"claims file must carry a claims list: {claims_path}")
        elif loaded not in (None, {}):
            raise FixtureError(f"claims file must be a list or object: {claims_path}")
    event_id = str(meta.get("event_id") or directory.name)
    return {
        "event_id": event_id,
        "meta": meta,
        "text": text,
        "claims": claims,
        "dir": directory,
    }


def fixture_fingerprint(event: Mapping[str, Any]) -> str:
    """夹具正文指纹；无正文时退回元数据指纹，保证 document_id 稳定。"""
    text = str(event.get("text") or "")
    if text:
        return fingerprint_text(text)
    meta = event.get("meta") or {}
    return util.sha256_text(util.canonical_json({
        "event_id": event.get("event_id"),
        "url": meta.get("url", ""),
        "title": meta.get("title", ""),
        "publish_date": meta.get("publish_date"),
    }))


def fixture_source_id(event: Mapping[str, Any], fallback: str = "") -> str:
    meta = event.get("meta") or {}
    return str(meta.get("source_id") or fallback or "")


def fixture_document(event: Mapping[str, Any], *, run_id: str, now: str = "") -> DocumentVersion:
    """由事件夹具构造内容寻址的 ``DocumentVersion``（document_id=make_id("D", run_id, fp)）。"""
    meta: Mapping[str, Any] = event.get("meta") or {}
    text = str(event.get("text") or "")
    fingerprint = fixture_fingerprint(event)
    document_id = util.make_id("D", run_id, fingerprint)
    related = meta.get("related_event_ids") or ()
    if isinstance(related, str):
        related = [related]
    return build_document(
        run_id=run_id,
        source_id=fixture_source_id(event),
        url=str(meta.get("url") or ""),
        text=text,
        publisher=str(meta.get("publisher") or ""),
        title=str(meta.get("title") or ""),
        doc_type=str(meta.get("doc_type") or "other"),
        source_family=str(meta.get("source_family") or ""),
        publish_date=meta.get("publish_date"),
        event_date=meta.get("event_date"),
        fetched_at=str(meta.get("fetched_at") or now or ""),
        access_level=str(meta.get("access_level") or AccessLevel.METADATA.value),
        locator_kind=str(meta.get("locator_kind") or "paragraph"),
        language=str(meta.get("language") or "zh"),
        related_document_ids=tuple(str(value) for value in related),
        notes=str(meta.get("notes") or ""),
        fingerprint=fingerprint,
    )


def fixture_item(event: Mapping[str, Any], *, rank: int = 0, run_id: str = "") -> ObservationItem:
    meta: Mapping[str, Any] = event.get("meta") or {}
    text = str(event.get("text") or "")
    document_id = ""
    if run_id:
        document_id = util.make_id("D", run_id, fixture_fingerprint(event))
    raw: dict[str, Any] = {
        "event_id": event.get("event_id"),
        "fixture_dir": str(event.get("dir") or ""),
        "claims": [dict(c) for c in (event.get("claims") or [])],
    }
    if document_id:
        raw["document_id"] = document_id
    return build_item(
        title=str(meta.get("title") or ""),
        url=str(meta.get("url") or ""),
        publisher=str(meta.get("publisher") or ""),
        source_id=fixture_source_id(event),
        source_family=str(meta.get("source_family") or ""),
        publish_date=meta.get("publish_date"),
        event_date=meta.get("event_date"),
        doc_type=str(meta.get("doc_type") or "other"),
        access_level=str(meta.get("access_level") or AccessLevel.METADATA.value),
        snippet=util.clip(text or str(meta.get("title") or ""), 240),
        rank=rank,
        identifiers={"event_id": event.get("event_id")},
        raw=raw,
        item_id=util.make_id("I", fixture_source_id(event), str(event.get("event_id") or ""),
                             str(rank)),
    )


def load_fixture_event(root: str | Path | None, event_id: str) -> dict | None:
    """按 event_id 或目录名查找事件夹具（找不到返回 None）。"""
    if not event_id:
        return None
    base = resolve_fixture_root(root)
    candidate = base / str(event_id)
    if candidate.is_dir() and (candidate / "meta.json").is_file():
        return load_event(candidate)
    for event_dir in iter_event_dirs(base):
        if event_dir.name == str(event_id):
            return load_event(event_dir)
        try:
            meta = util.load_json(event_dir / "meta.json")
        except (OSError, ValueError):
            continue
        if isinstance(meta, Mapping) and str(meta.get("event_id") or "") == str(event_id):
            return load_event(event_dir)
    return None


# --------------------------------------------------------------------------- #
# DocumentReader
# --------------------------------------------------------------------------- #
class DocumentReader:
    """读原件：URL / 夹具 / 账本内已登记文档 → ``ToolResult``。"""

    def __init__(self, policy, *, offline_only: bool = False,
                 fixture_root: str | Path | None = None,
                 transport=None, timeout: float = 20.0) -> None:
        self.policy = policy
        self.offline_only = bool(offline_only)
        self.fixture_root = fixture_root
        self.transport = transport or urllib_transport
        self.timeout = float(timeout)
        self.name = "read_document"

    # -- public ----------------------------------------------------------- #
    def read(self, request: ReadRequest, ctx: ConnectorContext | None = None) -> ToolResult:
        ctx = ctx or ConnectorContext(offline_only=self.offline_only)
        request = request or ReadRequest()
        try:
            if request.attachment_parent_id:
                return self._read_procurement_attachment(request, ctx)
            if request.document_ref:
                return self._read_document_ref(request, ctx)
            if request.fixture_id:
                return self._read_fixture(request, ctx)
            if request.url:
                return self._read_url(request, ctx)
        except TransportError as exc:
            return self._degraded(request, f"读原件失败: {exc}")
        except Exception as exc:  # pragma: no cover - defensive: never collapse to empty
            return self._degraded(request, f"读原件异常: {exc}")
        return blocked_result(
            self.name,
            "读原件需要 url、document_ref 或 fixture_id 之一",
            stop_reason="READ_TARGET_REQUIRED",
            request=request.to_dict(),
        )

    def _read_procurement_attachment(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        from .connectors.procurement import procurement_attachment_binding

        def failure(status: ObsStatus, error: str, reason: str, count: int) -> ToolResult:
            result = make_result(self.name, status, error=error, stop_reason=reason,
                               request=request.to_dict(), request_count=count,
                               per_source={request.source_id: source_status(
                                   request.source_id, status, error=error,
                                   limited=status is ObsStatus.BLOCKED)})
            result.retry_allowed = False
            return result

        if self.offline_only or ctx.offline_only:
            return failure(ObsStatus.BLOCKED, "离线模式不读取采购附件", "OFFLINE_ONLY", 0)
        if not ctx.store or not request.url or request.fixture_id or request.document_ref:
            return failure(ObsStatus.BLOCKED, "采购附件缺少已存公告关联", "PROCUREMENT_ATTACHMENT_UNBOUND", 0)
        parent = ctx.store.find_document(request.attachment_parent_id)
        if (not parent or parent.run_id != ctx.run_id or parent.source_id != request.source_id
                or parent.doc_type is not DocType.PROCUREMENT_NOTICE
                or parent.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                or not parent.publish_date or (parent.identifiers or {}).get("procurement_attachment")
                or not attachment_host_allowed(parent.url, request.url)):
            return failure(ObsStatus.BLOCKED, "采购附件与公告来源、批次、域或日期未核对",
                           "PROCUREMENT_ATTACHMENT_UNBOUND", 0)
        attachment = next((item for item in (parent.identifiers or {}).get("procurement_attachments", ())
                           if item.get("url") == request.url), None)
        binding = procurement_attachment_binding(
            parent, ctx.store.get_document_text(parent.document_id) or "",
            documents=ctx.store.list_documents(ctx.run_id), text_for=ctx.store.get_document_text)
        if not attachment or not binding or attachment.get("expected_type") not in {"pdf", "docx", "doc"}:
            return failure(ObsStatus.BLOCKED, "附件链接或采购人、标包编号未在公告原件中唯一核对",
                           "PROCUREMENT_ATTACHMENT_UNBOUND", 0)
        buyer, project_ref, scope_notice_id = binding
        policy = self.policy or ctx.policy
        if policy is not None and not policy.domain_allowed(request.url):
            return failure(ObsStatus.BLOCKED, "采购附件下载域不在白名单", "P_POLICY_DENIED", 0)

        headers = {**html_headers(), "Referer": parent.url.split("#", 1)[0]}
        count = 0
        precheck = gd_precheck_url(request.url)
        try:
            if precheck:
                count += 1
                check = self.transport(HttpRequest(
                    precheck, headers={**headers, "Accept": "application/json"},
                    timeout=self.timeout, redirect_allowed=lambda _: False, max_body_bytes=64 * 1024))
                status = classify_http_status(check.status)
                if status is not ObsStatus.OK:
                    return failure(status, f"广东交易附件下载预检 HTTP {check.status}",
                                   "PROCUREMENT_ATTACHMENT_PRECHECK", count)
                response = check.json()
                data = response.get("data") if isinstance(response, Mapping) and response.get("errcode") == 0 else None
                if not isinstance(data, Mapping) or data.get("allow") is not True or data.get("needCaptcha") is not False:
                    reason = "CAPTCHA_CHALLENGE" if isinstance(data, Mapping) and data.get("needCaptcha") else "ACCESS_DENIED"
                    return failure(ObsStatus.BLOCKED, "广东交易附件下载预检未授权自动读取", reason, count)
                if ctx.reserve_request is not None and not ctx.reserve_request():
                    return failure(ObsStatus.BLOCKED, "采购附件下载请求预算已用尽", "P_BUDGET_EXHAUSTED", count)
            count += 1
            response = self.transport(HttpRequest(
                request.url, headers=headers, timeout=self.timeout,
                redirect_allowed=lambda _: False, max_body_bytes=MAX_ATTACHMENT_BYTES))
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return failure(status, f"采购附件 HTTP {response.status}", "PROCUREMENT_ATTACHMENT_UNAVAILABLE", count)
            if len(response.body) > MAX_ATTACHMENT_BYTES or (response.url and response.url != request.url):
                return failure(ObsStatus.DEGRADED, "采购附件超过大小上限或下载位置改变",
                               "PROCUREMENT_ATTACHMENT_UNAVAILABLE", count)
            extracted = _extract_procurement_attachment(response.body, attachment["expected_type"])
        except (OSError, TransportError, ValueError) as exc:
            return failure(ObsStatus.DEGRADED, f"采购附件读取失败：{type(exc).__name__}",
                           "PROCUREMENT_ATTACHMENT_UNAVAILABLE", count)
        if not extracted:
            reason = "CAPTCHA_CHALLENGE" if looks_like_challenge(decode_body(response.body[:4096])) else "PROCUREMENT_ATTACHMENT_FORMAT"
            status = ObsStatus.BLOCKED if reason == "CAPTCHA_CHALLENGE" else ObsStatus.UNKNOWN_EMPTY
            return failure(status, "采购附件下载结果不是公告登记的文件格式", reason, count)

        text = util.redact_pii(str(extracted.get("text") or ""))[:request.max_chars]
        dates = set(extracted.get("publication_dates", ()))
        publish_date = next(iter(dates)) if len(dates) == 1 else parent.publish_date if not dates else None
        date_basis = "附件显式公开日期" if len(dates) == 1 else (
            "附件随关联公告公开，日期仅代表挂载公开" if not dates else "附件公开日期冲突")
        identifiers = {
            "procurement_attachment": True, "parent_notice_id": parent.document_id,
            "parent_notice_phase": parent.identifiers.get("trading_process", ""),
            "attachment_scope_notice_id": scope_notice_id,
            "buyer": buyer, "project_ref": project_ref, "publication_date_basis": date_basis,
            "attachment_role": attachment["attachment_role"],
            "attachment_sha256": util.sha256_bytes(response.body),
        }
        if ranges := extracted.get("pdf_page_ranges"):
            identifiers["pdf_page_ranges"] = ranges
        elif excerpts := _procurement_excerpt_ranges(text):
            identifiers["procurement_excerpt_ranges"] = excerpts
        if pdf_extraction := extracted.get("pdf_extraction"):
            identifiers["pdf_extraction"] = pdf_extraction
        note = f"{date_basis}。{extracted.get('note') or ''}".rstrip("。") + "。"
        document = build_document(
            run_id=ctx.run_id, source_id=request.source_id, url=request.url, title=attachment["title"],
            text=text, publisher=parent.publisher, doc_type=DocType.PROCUREMENT_NOTICE,
            source_family=parent.source_family, publish_date=publish_date, fetched_at=ctx.now,
            access_level=AccessLevel.ARTICLE_TEXT if text else AccessLevel.METADATA,
            locator_kind=str(extracted.get("locator_kind") or "none"), parent_document_id=parent.document_id,
            notes=note, identifiers=identifiers,
            fingerprint=util.digest_obj({"attachment_url": request.url,
                "parent_notice_id": parent.document_id, "text": text,
                "buyer": buyer, "project_ref": project_ref, "scope_notice_id": scope_notice_id,
                "attachment_sha256": identifiers["attachment_sha256"], "locator": ranges or ()}),
        )
        if extracted.get("kind") == "pdf" and not text:
            return self._pdf_parse_failure(request, request.source_id, document, note, request_count=count)
        return make_result(self.name, ObsStatus.OK,
                           per_source={request.source_id: source_status(request.source_id, ObsStatus.OK, count=1)},
                           documents=[ToolDocument(document, text)], request=request.to_dict(),
                           request_count=count, error=None if text else note)

    # -- branches --------------------------------------------------------- #
    def _read_document_ref(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        store = getattr(ctx, "store", None)
        if store is None:
            return blocked_result(
                self.name, "document_ref 读取需要账本（store 未提供）",
                stop_reason="STORE_NOT_AVAILABLE", request=request.to_dict(),
            )
        document = None
        for getter in ("find_document", "get_document"):
            finder = getattr(store, getter, None)
            if finder is None:
                continue
            try:
                document = finder(request.document_ref)
            except Exception:
                document = None
            if document is not None:
                break
        if document is None:
            return blocked_result(
                self.name, f"账本中未登记原件: {request.document_ref}",
                stop_reason="DOCUMENT_NOT_FOUND", request=request.to_dict(),
            )
        text = ""
        try:
            text = store.get_document_text(document.document_id) or ""
        except Exception:
            text = ""
        if not text:
            return blocked_result(
                self.name, f"原件 {document.document_id} 正文未保存",
                stop_reason="DOCUMENT_TEXT_MISSING", request=request.to_dict(),
                per_source={document.source_id: source_status(
                    document.source_id, ObsStatus.BLOCKED, count=0,
                    error="document text missing", limited=True)} if document.source_id else None,
            )
        if request.max_chars and len(text) > request.max_chars:
            text = text[: request.max_chars]
        per_source = {}
        if document.source_id:
            per_source[document.source_id] = source_status(
                document.source_id, ObsStatus.OK, count=1)
        return make_result(
            self.name, ObsStatus.OK, per_source=per_source,
            documents=[ToolDocument(document=document, text=text)],
            request=request.to_dict(), request_count=0,
        )

    def _read_fixture(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        try:
            event = load_fixture_event(self.fixture_root, request.fixture_id)
        except FixtureError as exc:
            return self._degraded(request, f"夹具读取失败: {exc}")
        if event is None:
            return empty_result(
                self.name,
                per_source={request.source_id or "fixtures": source_status(
                    request.source_id or "fixtures", ObsStatus.EMPTY, count=0)},
                request=request.to_dict(),
            )
        run_id = str(getattr(ctx, "run_id", "") or "")
        now = str(getattr(ctx, "now", "") or "")
        document = fixture_document(event, run_id=run_id, now=now)
        text = str(event.get("text") or "")
        if request.max_chars and len(text) > request.max_chars:
            text = text[: request.max_chars]
        source_id = document.source_id or (request.source_id or "fixtures")
        per_source = {source_id: source_status(source_id, ObsStatus.OK, count=1)}
        return make_result(
            self.name, ObsStatus.OK, per_source=per_source,
            documents=[ToolDocument(document=document, text=text)],
            request=request.to_dict(), request_count=0,
        )

    def _read_url(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        from .connectors.academic_portal import (
            TLS_CERTIFICATE_UNVERIFIED, campus_https_alias, campus_root,
            certificate_verification_failed,
        )

        policy = self.policy or ctx.policy
        input_request = request
        campus_scope = ""
        if request.source_id in {"S29", "S33"} and request.url.startswith("http://"):
            candidate = "https://" + request.url.removeprefix("http://")
            if campus_scope := campus_root(candidate, policy):
                request = replace(request, url=candidate)
        try:
            result = (self._fetch_url(request, ctx, campus_scope=campus_scope) if campus_scope
                      else self._fetch_url(request, ctx))
            if request is not input_request:
                result.request = {**input_request.to_dict(), "discovery_routes": {request.source_id: {
                    "provider": "official_campus_read", "steps": [
                        {"action": "read", "url": request.url, "alternate_for": input_request.url,
                         "status": result.status.value, "reason": result.stop_reason or "SAME_HOST_HTTPS"},
                    ],
                }}}
            return result
        except (TransportError, OSError) as exc:
            if not certificate_verification_failed(exc):
                raise
            result = self._degraded(request, f"读原件 HTTPS 证书校验失败: {exc}")
            result.stop_reason = TLS_CERTIFICATE_UNVERIFIED

        alternate = campus_https_alias(request.url, policy)
        steps = [{"action": "read", "url": request.url, "status": result.status.value,
                  "reason": TLS_CERTIFICATE_UNVERIFIED}]
        if alternate and (ctx.reserve_request is None or ctx.reserve_request()):
            try:
                alias_request = replace(request, url=alternate)
                result = self._fetch_url(alias_request, ctx,
                                         campus_scope=campus_root(alternate, policy))
            except (TransportError, OSError) as exc:
                result = self._degraded(request, f"同校 HTTPS 备用入口不可用: {exc}")
                if certificate_verification_failed(exc):
                    result.stop_reason = TLS_CERTIFICATE_UNVERIFIED
            result.request_count = 2
            steps.append({"action": "read", "url": alternate, "alternate_for": request.url,
                          "status": result.status.value, "reason": result.stop_reason or ""})
            if result.status is ObsStatus.DEGRADED:
                result.stop_reason = TLS_CERTIFICATE_UNVERIFIED
        elif alternate:
            steps.append({"action": "read", "url": alternate, "status": ObsStatus.BLOCKED.value,
                          "reason": "P_BUDGET_EXHAUSTED"})
        result.retry_allowed = False
        source_id = request.source_id or util.domain_of(request.url) or "web"
        result.request = {**input_request.to_dict(), "discovery_routes": {
            source_id: {"provider": "official_campus_read", "steps": steps},
        }}
        return result

    def _fetch_url(self, request: ReadRequest, ctx: ConnectorContext, *, campus_scope: str = ""
                   ) -> ToolResult:
        if self.offline_only or getattr(ctx, "offline_only", False):
            return blocked_result(
                self.name, "offline_only 模式禁止读取网络原件",
                stop_reason="OFFLINE_ONLY", request=request.to_dict(),
                per_source={request.source_id or "url": source_status(
                    request.source_id or "url", ObsStatus.BLOCKED, limited=True,
                    error="offline_only")},
            )
        policy = self.policy
        if (util.domain_of(request.url) == GD_ATTACHMENT_HOST
                and urlsplit(request.url).path.startswith("/ggzy-portal/base/sys-file/download/")):
            return blocked_result(
                self.name, "广东交易附件须从已读采购公告及权限预检进入",
                stop_reason="PROCUREMENT_ATTACHMENT_UNBOUND", request=request.to_dict(),
                per_source={request.source_id or "url": source_status(
                    request.source_id or "url", ObsStatus.BLOCKED, limited=True,
                    error="采购附件缺少公告挂载关联")})
        if policy is not None:
            try:
                allowed = bool(policy.domain_allowed(request.url))
            except Exception:
                allowed = True
            if not allowed:
                return blocked_result(
                    self.name, f"域白名单不允许读取: {util.domain_of(request.url)}",
                    stop_reason="P_POLICY_DENIED", request=request.to_dict(),
                    per_source={request.source_id or "url": source_status(
                        request.source_id or "url", ObsStatus.BLOCKED, limited=True,
                        error="domain not allowed")},
                )
        redirect_allowed = policy.domain_allowed if policy is not None else None
        if campus_scope:
            from .connectors.academic_portal import campus_root

            redirect_policy = policy or ctx.policy

            def redirect_allowed(url: str) -> bool:
                return campus_root(url, redirect_policy) == campus_scope

        http_request = HttpRequest(
            url=request.url,
            headers={**html_headers(), "Accept-Encoding": "identity"},
            timeout=self.timeout,
            max_body_bytes=MAX_PUBLIC_DOCUMENT_BYTES,
            redirect_allowed=redirect_allowed,
        )
        response = self.transport(http_request)
        status = classify_http_status(response.status)
        source_id = request.source_id or util.domain_of(request.url) or "web"
        final_url = response.url or request.url
        location = next((value for key, value in response.headers.items()
                         if str(key).lower() == "location"), "")
        if redirect_allowed is not None and (not redirect_allowed(final_url) or
                (300 <= response.status < 400 and location and
                 not redirect_allowed(urljoin(final_url, location)))):
            return blocked_result(
                self.name, "跳转后的原件域名不在白名单",
                stop_reason="P_POLICY_DENIED", request=request.to_dict(),
                per_source={source_id: source_status(source_id, ObsStatus.BLOCKED,
                                                     limited=True, error="redirect domain not allowed")},
            )
        if status is not ObsStatus.OK:
            error = f"HTTP {response.status} for {request.url}"
            per_source = {source_id: source_status(
                source_id, status, count=0, error=error,
                limited=status is ObsStatus.BLOCKED)}
            if status is ObsStatus.BLOCKED:
                return blocked_result(self.name, error, request=request.to_dict(),
                                      per_source=per_source,
                                      stop_reason="DOCUMENT_NOT_FOUND" if response.status in (404, 410)
                                      else "ACCESS_DENIED")
            return make_result(self.name, status, per_source=per_source,
                               request=request.to_dict(), error=error)
        if campus_scope:
            request = replace(request, url=final_url)
        try:
            body = _public_document_body(response.body)
        except (OSError, EOFError, ValueError, zlib.error):
            error = "公开原件压缩无效或超过读取大小上限"
            return make_result(self.name, ObsStatus.DEGRADED, request=request.to_dict(), error=error,
                               per_source={source_id: source_status(source_id, ObsStatus.DEGRADED, error=error)})
        expected_type = request.expected_type
        if expected_type == "html" and urlsplit(final_url).path.casefold().endswith(".pdf"):
            expected_type = "pdf"
        extracted = extract_document_text(body, response.content_type, expected_type)
        text = util.redact_pii(str(extracted.get("text") or ""))
        title = str(extracted.get("title") or "")
        if title.strip().casefold() in _MISSING_PAGE_TITLES:
            return blocked_result(
                self.name, "站点返回错误页，原件不可用", request=request.to_dict(),
                stop_reason="DOCUMENT_NOT_FOUND",
                per_source={source_id: source_status(source_id, ObsStatus.BLOCKED,
                                                     error="error page", limited=True)},
            )
        if str(extracted.get("kind")) in {"html", "text"} and looks_like_challenge(
                f"{title}\n{text[:800]}"):
            return blocked_result(
                self.name, "页面疑似人机验证/访问挑战，正文不可用",
                stop_reason="CAPTCHA_CHALLENGE", request=request.to_dict(),
                per_source={source_id: source_status(
                    source_id, ObsStatus.BLOCKED, limited=True,
                    error="captcha challenge")},
            )
        if (util.domain_of(final_url) == "gdzbcg.com.cn"
                and urlsplit(final_url).path == "/display.php"
                and all(marker in util.norm_for_match(text)
                        for marker in ("权限不足", "无法查看信息", "请重新登录"))):
            return blocked_result(
                self.name, "采购公告正文需登录", stop_reason="ACCESS_DENIED",
                request=request.to_dict(), per_source={source_id: source_status(
                    source_id, ObsStatus.BLOCKED, error="采购公告正文需登录", limited=True)})
        html_body_scope = ""
        index_entries = []
        is_html = extracted.get("kind") == "html"
        if is_html:
            html = decode_body(body, response.content_type)
            focus = select_html_body(html)
            if focus:
                _, body_text, _, project_rows = _html_details(focus.markup)
                if (len(re.sub(r"\s+", "", body_text)) >= 24
                        and project_rows == extracted.get("project_rows", [])
                        and not looks_like_challenge(body_text[:800])):
                    text = util.redact_pii(body_text)
                    html_body_scope = focus.scope
                    if focus.heading:
                        title = html_to_text(focus.heading)[1] or title
            elif not extracted.get("project_rows"):
                index_entries = select_html_index(html, final_url)
                if index_entries:
                    text = "\n".join(f"{entry['title']} {entry['publish_date']}" for entry in index_entries)
        html_body_fallback = is_html and not (html_body_scope or index_entries)
        truncated = bool(request.max_chars and len(text) > request.max_chars)
        note = str(extracted.get("note") or "")
        if html_body_fallback:
            note = "未能可靠限定正文范围，使用整页文本回退"
        page_ranges = extracted.get("pdf_page_ranges") or ()
        if (source_id == "S41" and extracted.get("kind") == "pdf" and len(page_ranges) >= 12
                and sum(end > start for start, end in page_ranges) <= len(page_ranges) // 8
                and len(text.strip()) < max(500, len(page_ranges) * 8)):
            note = "项目附件主要为扫描页。已定位原件，需按原页核对正文。"
            checksum = util.sha256_bytes(response.body)
            document = self._build_web_document(request, ctx, title="", text="", note=note,
                locator_kind="page", access_level=AccessLevel.METADATA, identifiers={"pdf_sha256": checksum,
                    "pdf_extraction": {**extracted["pdf_extraction"], "status": "scan_likely",
                                       "recovery_action": "inspect_original_pages"}})
            if (folder := getattr(ctx.store, "documents_dir", None)) is not None:
                filename = f"{document.document_id}.pdf"
                try:
                    (util.ensure_dir(folder) / filename).write_bytes(response.body)
                    document.identifiers["pdf_local_copy"] = filename
                except OSError:
                    pass  # Still retain the URL, fingerprint and review status.
            return self._pdf_parse_failure(request, source_id, document, note)
        if truncated:
            ranges = extracted.get("pdf_page_ranges")
            if request.expected_type == DocType.ANNUAL_REPORT.value and ranges:
                text, ranges, focus = _annual_report_excerpt(text, ranges, request.max_chars)
                extracted["pdf_page_ranges"] = ranges
                if focus:
                    extracted["pdf_budget_pages"] = focus
                    note = f"{note} 已保留重要在建工程表所在的原 PDF 页".strip()
            elif request.project_scope and ranges:
                text, extracted["pdf_page_ranges"] = _project_pdf_excerpt(text, ranges, request.max_chars,
                                                                         request.project_scope)
                note = f"{note} 已优先保留精确项目段落所在的原 PDF 页".strip()
            elif is_html and request.project_scope.get("kind") == "research_grant":
                reference = request.project_scope["project_id"].casefold()
                rows = [row for row in extracted.get("project_rows", ())
                        if row.get("number", "").casefold() == reference and row.get("quote")]
                if len(rows) == 1 and util.find_quote(rows[0]["quote"], text).found:
                    row = rows[0]
                    excerpt = "\n\n" + "\n".join(filter(None, (row.get("funding_header"), row["quote"])))
                    if len(excerpt) < request.max_chars // 2 and not util.find_quote(
                            row["quote"], text[:request.max_chars]).found:
                        text = text[:request.max_chars - len(excerpt)] + excerpt
                        note = f"{note} 已保留精确批准号所在的原表行".strip()
                text = text[:request.max_chars]
            else:
                text = text[: request.max_chars]
        if not text:
            if extracted.get("kind") == "pdf":
                document = self._build_web_document(
                    request, ctx, title="", text="", note=note,
                    locator_kind="page", access_level=AccessLevel.METADATA,
                    identifiers={"pdf_extraction": extracted["pdf_extraction"]})
                return self._pdf_parse_failure(request, source_id, document, note)
            if looks_like_challenge(extracted.get("text") or decode_body(body)):
                return blocked_result(
                    self.name, "页面疑似人机验证/访问挑战，正文不可用",
                    stop_reason="CAPTCHA_CHALLENGE", request=request.to_dict(),
                    per_source={source_id: source_status(
                        source_id, ObsStatus.BLOCKED, limited=True,
                        error="captcha challenge")},
                )
            return make_result(
                self.name, ObsStatus.UNKNOWN_EMPTY,
                per_source={source_id: source_status(
                    source_id, ObsStatus.UNKNOWN_EMPTY, count=0,
                    error="200 but no extractable text")},
                request=request.to_dict(), error="HTTP 200 但未抽取到正文",
            )
        declared = declared_access_level(ctx, request.source_id,
                                         default=AccessLevel.FULL_TEXT)
        if source_id == "S29":
            from .connectors.bocha import named_grant_review

            declared = AccessLevel.METADATA
            policy = self.policy or getattr(ctx, "policy", None)
            publishers = set(policy.get("first_party_publishers", ()) or ()) if policy is not None else set()
            grant_original = request.project_scope.get("kind") == "research_grant"
            official = all(util.official_cn_domain_rank(url) < 3 or (
                urlsplit(url).scheme == "https" and (util.domain_of(url) in publishers
                                                   or (grant_original and named_grant_review(url, ctx.config))))
                for url in (request.url, final_url))
            content_type = response.content_type.partition(";")[0].strip().lower()
            if official and extracted.get("kind") == "pdf" and body.lstrip().startswith(b"%PDF-"):
                declared = AccessLevel.ARTICLE_TEXT if truncated else AccessLevel.FULL_TEXT
            elif (official and extracted.get("kind") == "html"
                  and content_type in {"text/html", "application/xhtml+xml"}):
                declared = AccessLevel.ARTICLE_TEXT
        dates = set(extracted.get("publication_dates") or ())
        if extracted.get("kind") == "html":
            dates.update(_publisher_page_dates(final_url, body, response.content_type))
        archive_date = _archive_publication_date(final_url, str(extracted.get("kind")))
        publish_date = None
        if index_entries:
            if declared.rank > AccessLevel.INDEX.rank:
                declared = AccessLevel.INDEX
            note = "栏目索引，公开日期归属各条目"
        elif len(dates) > 1:
            note = f"{note} 原件公开日期冲突，待复核".strip()
        elif dates:
            publish_date = next(iter(dates))
            note = f"{note} 日期依据：原件公开日期字段".strip()
        elif archive_date:
            publish_date = archive_date
            note = f"{note} 日期依据：发布机构归档路径 {urlsplit(final_url).path}".strip()
        elif request.project_scope.get("kind") == "environmental_attachment":
            publish_date = request.project_scope["publication_date"]
            note = f"{note} 日期依据：官方公示页挂载日期".strip()
        identifiers = {key: extracted[key] for key in (
            "project_rows", "pdf_page_ranges", "pdf_budget_pages", "pdf_extraction")
                       if extracted.get(key)}
        if html_body_scope:
            identifiers["html_body_scope"] = html_body_scope
        elif index_entries:
            identifiers["html_index_entries"] = index_entries
        elif html_body_fallback:
            identifiers["html_body_fallback"] = "full_page"
        if request.candidate_scope:
            identifiers["candidate_scope"] = request.candidate_scope
        if (extracted.get("kind") == "html" and util.domain_of(final_url).endswith(".gov.cn")
                and publish_date and not index_entries and re.search(r"环境影响|环评", title)):
            from .connectors.project_trace import project_attachment_links

            links = project_attachment_links(html, final_url, self.policy or ctx.policy, environment=True)
            if links:
                identifiers["environmental_attachments"] = links
        if request.project_scope.get("kind") == "environmental_attachment":
            identifiers["environmental_parent_document_id"] = request.project_scope["origin_document_id"]
        if (source_id == "S11" and request.expected_type == DocType.ANNUAL_REPORT.value and publish_date
                and util.domain_of(final_url) in {"cninfo.com.cn", "static.cninfo.com.cn"}
                and identifiers.get("pdf_page_ranges")):
            rows = construction_budget_rows(text, identifiers["pdf_page_ranges"],
                                             identifiers.get("pdf_budget_pages", ()))
            if rows:
                identifiers["construction_budget_rows"] = rows
        if (source_id in {"S11", "S41"} and extracted.get("kind") == "pdf" and publish_date
                and util.domain_of(final_url) in {"cninfo.com.cn", "static.cninfo.com.cn"}
                and ctx.config is not None and ctx.config.thresholds.get("qualification.bounded_weak_evidence", False)):
            layout = _construction_balance_layout(body, text, identifiers.get("pdf_page_ranges", ()))
            if layout:
                identifiers["pdf_construction_balance_layout"] = layout
        if (expected_doc_type(request.expected_type) is DocType.PROCUREMENT_NOTICE
                and extracted.get("kind") == "html" and declared in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)):
            files = html_procurement_attachments(final_url, decode_body(response.body, response.content_type))
            if files:
                identifiers["procurement_attachments"] = files
        if source_id == "S40" or (source_id == "S33" and request.expected_type == DocType.FACILITY_NOTICE.value):
            from .connectors.lab_operations import official_lab_url, public_lab_links

            source_policy = policy or getattr(ctx, "policy", None)
            if source_policy is None or not official_lab_url(final_url, source_policy):
                return blocked_result(self.name, "实验室原件跳转至未获准的来源",
                                      request=request.to_dict(), stop_reason="P_POLICY_DENIED")
            if extracted.get("kind") == "html" and not index_entries:
                linked = public_lab_links(html, final_url, source_policy,
                                          allow_generic_file=request.lab_attachment_hints)
                if linked:
                    identifiers["lab_links"] = linked
        if source_id == "S43":
            from .connectors.regional_projects import project_mentioned, regional_publisher

            scope = request.project_scope
            if not scope or not regional_publisher(final_url, policy or getattr(ctx, "policy", None)):
                return blocked_result(self.name, "地方项目原件须有登记的候选及正式发布方",
                                      request=request.to_dict(), stop_reason="P_DEPENDENCY_UNMET")
            identifiers["regional_evidence"] = {
                **scope, "bound": not index_entries and project_mentioned(f"{title}\n{text}", scope["titles"])}
        if source_id == "S41":
            from .connectors.project_trace import (declared_project_scope, parent_acceptance_matches,
                                                   project_attachment_links, project_in, project_publisher)

            scope = request.project_scope
            if not scope or not project_publisher(final_url, policy or getattr(ctx, "policy", None)):
                return blocked_result(self.name, "项目补证原件缺少已验证范围或正式发布方",
                                      request=request.to_dict(), stop_reason="P_DEPENDENCY_UNMET")
            normalized = util.norm_for_match(text)
            identity = (util.domain_of(final_url) == scope.get("issuer_host")
                        or any(util.norm_for_match(label) in normalized for label in scope["issuer_labels"] if label)
                        or bool(scope.get("security_code") and re.search(
                            rf"(?:证券|股票)代码\s*[:：]?\s*{re.escape(scope['security_code'])}\b", text)))
            named_balance = (not is_html and util.domain_of(final_url) in {"cninfo.com.cn", "static.cninfo.com.cn"}
                             and scope.get("kind") in {"budget", "declared"}
                             and construction_progress_row(text, identifiers.get("pdf_page_ranges", ()), scope.get("title", "")))
            bound = bool(not index_entries and identity and (project_in(f"{title} {text}", scope) or named_balance))
            parent_only = bool(not bound and not index_entries and identity and is_html
                               and parent_acceptance_matches(f"{title} {text}", scope))
            if bound:
                scope = declared_project_scope(text, scope)
            identifiers["project_trace"] = {**scope, "bound": bound, "parent_project_only": parent_only}
            if (bound or parent_only) and is_html:
                from .connectors.lab_operations import public_lab_links

                html = decode_body(response.body, response.content_type)
                project_policy = policy or getattr(ctx, "policy", None)
                links = project_attachment_links(html, final_url, project_policy)
                if bound:
                    links.extend(public_lab_links(html, final_url, project_policy))
                identifiers["project_links"] = links
        document = self._build_web_document(
            request, ctx, title=title, text=text,
            note=note, locator_kind="none" if index_entries else str(extracted.get("locator_kind") or "paragraph"),
            access_level=declared, publish_date=publish_date,
            identifiers=identifiers)
        return make_result(
            self.name, ObsStatus.OK,
            per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)},
            documents=[ToolDocument(document=document, text=text)],
            request=request.to_dict(),
        )

    def _build_web_document(self, request: ReadRequest, ctx: ConnectorContext, *,
                            title: str, text: str, note: str, locator_kind: str,
                            access_level: AccessLevel, publish_date: str | None = None,
                            identifiers: Mapping[str, Any] | None = None) -> DocumentVersion:
        run_id = str(getattr(ctx, "run_id", "") or "")
        now = str(getattr(ctx, "now", "") or "")
        source_id = request.source_id or util.domain_of(request.url) or "web"
        doc_type = expected_doc_type(request.expected_type, request.url)
        fingerprint = (identifiers or {}).get("pdf_sha256")
        if identifiers and (attachments := identifiers.get("procurement_attachments")):
            fingerprint = util.digest_obj({"text": text, "notice_url": request.url,
                                           "procurement_attachments": attachments})
        elif identifiers and "pdf_page_ranges" in identifiers:
            retained = {key: identifiers[key] for key in ("pdf_page_ranges", "pdf_construction_balance_layout")
                        if key in identifiers}
            fingerprint = util.digest_obj({"text": text, **retained})
        elif identifiers and "html_index_entries" in identifiers:
            doc_type = DocType.OTHER
            fingerprint = util.digest_obj({"url": request.url, "html_index_entries": identifiers["html_index_entries"]})
        return build_document(
            run_id=run_id,
            source_id=source_id,
            url=request.url,
            text=text,
            publisher=util.domain_of(request.url),
            title=title,
            doc_type=doc_type,
            source_family=util.domain_of(request.url),
            publish_date=publish_date,
            fetched_at=now,
            access_level=access_level,
            locator_kind=locator_kind,
            notes=note,
            identifiers=identifiers,
            fingerprint=fingerprint,
        )

    def _pdf_parse_failure(self, request: ReadRequest, source_id: str, document: DocumentVersion, note: str,
                           *, request_count: int = 1) -> ToolResult:
        result = make_result(
            self.name, ObsStatus.DEGRADED,
            per_source={source_id: source_status(source_id, ObsStatus.DEGRADED, error=note)},
            documents=[ToolDocument(document=document, text="")],
            request=request.to_dict(), error=note, request_count=request_count,
            stop_reason="PDF_PARSE_FAILED",
        )
        result.retry_allowed = False
        return result

    def _degraded(self, request: ReadRequest, error: str) -> ToolResult:
        source_id = request.source_id or util.domain_of(request.url) or "web"
        return make_result(
            self.name, ObsStatus.DEGRADED, error=error,
            per_source={source_id: source_status(source_id, ObsStatus.DEGRADED,
                                                 error=error)},
            request=request.to_dict(),
        )


class DocumentReaderConnector:
    """把 ``DocumentReader`` 包装成 ``read_document`` 工具连接器。"""

    connector_type = "reader"
    serves_any_source = True

    def __init__(self, reader: DocumentReader | None = None, *, policy=None,
                 offline_only: bool = False, fixture_root: str | Path | None = None,
                 transport=None, name: str = "read_document") -> None:
        self.name = name
        self.source_ids: tuple[str, ...] = ()
        self.reader = reader or DocumentReader(
            policy, offline_only=offline_only, fixture_root=fixture_root,
            transport=transport)

    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": [],
            "offline_only": bool(self.reader.offline_only),
            "supports": ["url", "document_ref", "fixture_id"],
        }

    def search(self, request, ctx) -> ToolResult:
        return blocked_result(self.name, "read_document 连接器不提供检索入口",
                              stop_reason="SEARCH_NOT_SUPPORTED",
                              request=getattr(request, "to_dict", lambda: {})())

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        return self.reader.read(request, ctx)


class HttpHtmlConnector(DocumentReaderConnector):
    """Public web page reader connector without automatic site search."""

    connector_type = "http_html"
    serves_any_source = False

    def __init__(self, source_ids=(), *, reader: DocumentReader | None = None,
                 policy: Any = None, offline_only: bool = False, transport=None,
                 timeout: float = 20.0, name: str | None = None) -> None:
        super().__init__(
            reader or DocumentReader(
                policy, offline_only=offline_only, transport=transport, timeout=timeout),
            name=name or "read_document",
        )
        self.source_ids = tuple(str(s) for s in source_ids)

    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "supports": ["url"],
            "access_level": "full_text",
            "offline_only": bool(self.reader.offline_only),
            "note": "只读公开页；无自动站内检索入口，403/验证码记 blocked",
        }

    def search(self, request, ctx) -> ToolResult:
        sources = tuple(getattr(request, "sources", ()) or self.source_ids)
        return blocked_result(
            self.name,
            "http_html 连接器只支持读取已知公开页 URL，不提供站内检索；"
            "请先在人工/官方入口取得链接，再用 read_document 读取",
            stop_reason="SEARCH_NOT_SUPPORTED",
            per_source=per_source_statuses(sources, ObsStatus.BLOCKED, limited=True),
            request=getattr(request, "to_dict", lambda: {})(),
        )


__all__ = [
    "DEFAULT_FIXTURE_DIRNAME",
    "DocumentReader",
    "DocumentReaderConnector",
    "HttpHtmlConnector",
    "FixtureError",
    "decode_body",
    "default_fixture_root",
    "expected_doc_type",
    "extract_document_text",
    "extract_pdf_text",
    "pdf_parser_available",
    "fixture_document",
    "fixture_fingerprint",
    "fixture_item",
    "fixture_source_id",
    "html_to_text",
    "iter_event_dirs",
    "load_event",
    "load_fixture_event",
    "looks_like_challenge",
    "resolve_fixture_root",
    "strip_markup",
]

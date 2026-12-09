"""Read public PDF supplements with an exact repository relationship to a paper DOI."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..base import ConnectorContext, HttpRequest, ReadRequest, TransportError, build_item
from ..base import classify_http_status, html_headers
from ..reader import extract_document_text
from .publisher_papers import _document, _retain_pdf


FIGSHARE_ARTICLES = "https://api.figshare.com/v2/articles"
_DOWNLOADS = "https://ndownloader.figshare.com/files"
_MAX_PDF_BYTES = 16 * 1024 * 1024
_ARTICLE = re.compile(re.escape(FIGSHARE_ARTICLES) + r"/([1-9]\d*)")
_STORAGE = re.compile(r"s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com")
_METHODS = re.compile(
    r"(?im)^[ \t]*(?:\d+(?:\.\d+)*[.)]?[ \t]+)?"
    r"(?:experimental(?: section| procedures?| methods?| details)?|materials and methods|"
    r"methods|materials, reagents, and methods|实验方法|实验部分|材料与方法)[ \t]*$"
)


def supplement_record_url(url: str) -> bool:
    return _ARTICLE.fullmatch(url) is not None


def _parent_doi(record: Mapping) -> str:
    return str(record.get("resource_doi") or "").strip().lower().removeprefix("https://doi.org/")


def search_supplement(doi: str, source_id: str, transport, timeout: float):
    """Resolve at most one public repository record by its exact parent DOI."""
    body = json.dumps({"search_for": doi, "resource_doi": doi, "limit": 5}).encode()
    try:
        response = transport(HttpRequest(
            url=f"{FIGSHARE_ARTICLES}/search", method="POST", body=body, timeout=timeout,
            headers={**html_headers(), "Accept": "application/json", "Content-Type": "application/json"},
            max_body_bytes=1_000_000, redirect_allowed=lambda _: False,
        ))
        if response.status != 200:
            return classify_http_status(response.status), None
        records = response.json()
        if not isinstance(records, list):
            return ObsStatus.DEGRADED, None
    except (OSError, TransportError, ValueError):
        return ObsStatus.DEGRADED, None
    matches = {str(record["id"]): record for record in records
               if isinstance(record, Mapping) and _parent_doi(record) == doi
               and re.fullmatch(r"[1-9]\d*", str(record.get("id") or ""))}
    if len(matches) != 1:
        return (ObsStatus.UNKNOWN_EMPTY if matches else ObsStatus.EMPTY), None
    record_id, record = next(iter(matches.items()))
    item = build_item(
        title=util.norm_text(str(record.get("title") or "")) or doi,
        url=f"{FIGSHARE_ARTICLES}/{record_id}", source_id=source_id, publisher="Figshare",
        doc_type=DocType.PAPER, access_level=AccessLevel.METADATA,
        publish_date=util.iso_date(record.get("published_date")),
        identifiers={"doi": doi, "discovery_route": "repository_supplement"},
    )
    return ObsStatus.OK, item


def read_supplement(request: ReadRequest, ctx: ConnectorContext, *, doi: str, transport, timeout: float):
    """Verify public repository metadata and archive one linked, bounded PDF."""
    record_id = _ARTICLE.fullmatch(request.url)[1]
    count = 0

    def fetch(url: str, accept: str, limit: int):
        nonlocal count
        if count and ctx.reserve_request is not None and not ctx.reserve_request():
            return None
        count += 1
        return transport(HttpRequest(
            url=url, headers={**html_headers(), "Accept": accept}, timeout=timeout,
            max_body_bytes=limit, redirect_allowed=lambda _: False,
        ))

    if ctx.policy is not None and not ctx.policy.domain_allowed(request.url):
        return ObsStatus.BLOCKED, "补充材料元数据入口不在许可范围", count, None
    try:
        response = fetch(request.url, "application/json", 1_000_000)
        if response.status != 200:
            return classify_http_status(response.status), f"补充材料元数据 HTTP {response.status}", count, None
        record = response.json()
        if (not isinstance(record, Mapping) or str(record.get("id")) != record_id
                or record.get("is_public") is not True or _parent_doi(record) != doi):
            return ObsStatus.BLOCKED, "公开补充材料与请求的论文 DOI 不匹配", count, None
        files = []
        for entry in record.get("files") or ():
            if not isinstance(entry, Mapping) or entry.get("is_link_only") is True:
                continue
            file_id = str(entry.get("id") or "")
            if (re.fullmatch(r"[1-9]\d*", file_id) and entry.get("download_url") == f"{_DOWNLOADS}/{file_id}"
                    and str(entry.get("name") or "").lower().endswith(".pdf")
                    and isinstance(entry.get("size"), int) and 0 < entry["size"] <= _MAX_PDF_BYTES):
                files.append(entry)
        if not files:
            return ObsStatus.EMPTY, "补充材料记录没有可读取的公开 PDF", count, None
        entry = min(files, key=lambda file: (
            not re.search(r"(?:supp|support|method|[_-]si[_-])", str(file.get("name")), re.I),
            int(file["id"]),
        ))
        url = entry["download_url"]
        if ctx.policy is not None and not ctx.policy.domain_allowed(url):
            return ObsStatus.BLOCKED, "补充材料文件入口不在许可范围", count, None
        response = fetch(url, "application/pdf", _MAX_PDF_BYTES)
        if response is not None and response.status in {301, 302, 303, 307, 308}:
            link = next((value for key, value in response.headers.items() if key.lower() == "location"), "")
            endpoint = urlsplit(link)
            # A public repository's file redirect may point to its signed storage URL. Never persist it.
            path = rf"/pstorage-[A-Za-z0-9-]+/{entry['id']}/[^/]+"
            if (endpoint.scheme != "https" or endpoint.netloc != endpoint.hostname or endpoint.fragment
                    or not _STORAGE.fullmatch(endpoint.hostname or "") or not re.fullmatch(path, endpoint.path)):
                return ObsStatus.BLOCKED, "补充材料文件重定向与登记文件不符", count, None
            response = fetch(link, "application/pdf", _MAX_PDF_BYTES)
        if response is None:
            return ObsStatus.UNKNOWN_EMPTY, "剩余请求预算不足，补充材料 PDF 待回读", count, None
        if response.status != 200:
            return classify_http_status(response.status), f"补充材料 PDF HTTP {response.status}", count, None
        body = response.body
        expected_md5 = entry.get("computed_md5")
        if (not body.startswith(b"%PDF-") or len(body) != entry["size"]
                or (expected_md5 and hashlib.md5(body, usedforsecurity=False).hexdigest() != expected_md5)):
            return ObsStatus.BLOCKED, "补充材料 PDF 与公开登记文件不一致", count, None
        extracted = extract_document_text(body, response.content_type, "pdf")
        original = extracted.get("text") or ""
        text, ranges = _retain_pdf(original, extracted.get("pdf_page_ranges") or (), request.max_chars)
        if len(text) < 500:
            return ObsStatus.UNKNOWN_EMPTY, "补充材料 PDF 未提取到可核正文", count, None
    except (OSError, TransportError, ValueError, AttributeError, TypeError):
        return ObsStatus.DEGRADED, "补充材料读取失败", count, None

    methods = _METHODS.search(text)
    identifiers = {"methods_available": methods is not None, "paper_supplement": True,
                   "repository_doi": str(record.get("doi") or ""), "repository_record_url": request.url,
                   "file_sha256": util.sha256_bytes(body)}
    if methods:
        identifiers["paper_sections"] = [{"section_id": "supplement-methods", "role": "methods",
                                          "heading": methods.group().strip(), "start": methods.start(),
                                          "end": len(text)}]
    document = _document(
        request, ctx, url, text, util.norm_text(str(record.get("title") or "")) or doi,
        "Figshare", util.iso_date(record.get("published_date")), doi, AccessLevel.ARTICLE_TEXT, [], ranges,
        extra_identifiers=identifiers, notes="核对论文 DOI 后读取公开补充材料 PDF，按附件自身内容定位。",
    )
    return ObsStatus.OK, "", count, document

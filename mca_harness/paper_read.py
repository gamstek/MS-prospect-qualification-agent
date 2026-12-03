"""Read one public paper identifier or original without starting a research batch."""

from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit

from . import util
from .domain import AccessLevel, DocType, ObsStatus
from .tools.base import ConnectorContext, ReadRequest, TransportError, urllib_transport
from .tools.connectors.open_paper_methods import OpenPaperMethodsConnector, normal_doi
from .tools.connectors.publisher_papers import arxiv_id_for_doi, publisher_route
from .tools.reader import DocumentReader


_MAX_REQUESTS = 4
_MAX_CHARS = 80_000
_MAX_BODY_BYTES = 64 * 1024 * 1024
_ARXIV_DOI = "10.48550/arxiv."
_DOI_HOSTS = {"doi.org", "dx.doi.org", "www.doi.org"}
_ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org"}
_SEARCH_HOSTS = {"api.bocha.cn", "api.openalex.org", "api.crossref.org"}
_SECRET_QUERY_KEYS = {"apikey", "accesstoken", "authtoken", "password", "secret", "signature", "token"}


def _public_url(url: str, *, schemes=("https",)):
    if not url or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        raise ValueError("请输入有效的公开论文链接。")
    parts = urlsplit(url)
    if (parts.scheme not in schemes or parts.port not in (None, 443)
            or parts.username is not None or parts.password is not None
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", parts.hostname or "", re.I)):
        raise ValueError("论文链接需使用公开 HTTPS 域名和标准端口。")
    if any(re.sub(r"[^a-z]", "", key.lower()) in _SECRET_QUERY_KEYS
           for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise ValueError("请提供不含凭证的公开论文链接。")
    return parts


def _search_endpoint(host: str) -> bool:
    return host in _SEARCH_HOSTS or host.startswith("scholar.google.")


def _paper_target(value: str) -> tuple[str, str, bool]:
    value = value.strip()
    doi = ""
    if value.lower().startswith(("http://", "https://")):
        parts = _public_url(value, schemes=("https", "http"))
        if parts.hostname in _DOI_HOSTS:
            doi = normal_doi(unquote(parts.path.lstrip("/")))
        elif parts.hostname in _ARXIV_HOSTS:
            match = re.fullmatch(r"/(abs|html|pdf)/(.+)", unquote(parts.path))
            if match:
                identifier = match[2].removesuffix(".pdf") if match[1] == "pdf" else match[2]
                if arxiv_id := arxiv_id_for_doi(_ARXIV_DOI + identifier):
                    doi = _ARXIV_DOI + arxiv_id
        else:
            if parts.scheme != "https":
                raise ValueError("论文原件链接需使用 HTTPS。")
            if _search_endpoint(parts.hostname):
                raise ValueError("请粘贴搜索结果指向的出版社或 arXiv 原件链接，或提供 DOI。")
            return parts._replace(fragment="").geturl(), "", False
    else:
        doi = normal_doi(value)
        if not doi:
            identifier = re.sub(r"^arxiv:\s*", "", value, flags=re.I)
            if arxiv_id := arxiv_id_for_doi(_ARXIV_DOI + identifier):
                doi = _ARXIV_DOI + arxiv_id
    if not doi or (doi.startswith(_ARXIV_DOI) and not arxiv_id_for_doi(doi)):
        raise ValueError("请输入 DOI、arXiv 编号，或公开论文原件链接。")
    if url := publisher_route(doi):
        return url, doi, True
    return "https://doi.org/" + quote(doi, safe="/"), doi, False


def read_known_paper(value: str, config, *, offline: bool = False, transport=None) -> dict:
    result = {"status": "blocked", "request_count": 0, "error": None,
              "url": None, "doi": None, "document": None}
    try:
        url, doi, exact_publisher = _paper_target(value)
    except ValueError as exc:
        return {**result, "status": "invalid_input", "error": str(exc)}

    policy = config.policy
    result.update(url=util.redact_pii(url), doi=doi or None)

    def allowed(candidate: str) -> bool:
        try:
            host = _public_url(candidate).hostname
        except ValueError:
            return False
        if not exact_publisher and _search_endpoint(host):
            return False
        return policy.domain_allowed(candidate)

    if ((policy.tool_allowlist and "read_document" not in policy.tool_allowlist) or not allowed(url)):
        return {**result, "error": "读取工具或论文域名不在项目许可范围。"}
    if offline:
        return {**result, "status": "preview"}

    send = transport or urllib_transport
    final_url = url

    def fetch(request):
        # Count every HTTP hop and keep redirects inside the original reader's policy.
        nonlocal final_url
        while allowed(request.url) and result["request_count"] < _MAX_REQUESTS:
            result["request_count"] += 1
            limit = request.max_body_bytes or _MAX_BODY_BYTES
            response = send(replace(request, redirect_allowed=lambda _: False, max_body_bytes=limit))
            if len(response.body) > limit:
                raise TransportError("论文原件下载超过大小上限。")
            if response.status not in {301, 302, 303, 307, 308}:
                final_url = response.url or request.url
                return response
            location = next((value for key, value in response.headers.items() if key.lower() == "location"), "")
            if not location or request.redirect_allowed is None:
                return response
            target = urljoin(request.url, location)
            if not allowed(target) or not request.redirect_allowed(target):
                return response
            request = replace(request, url=target)
        raise TransportError("原件跳转超过次数上限，或下载域名不在许可范围。")

    ctx = ConnectorContext(config=config, policy=policy, now=util.utc_now_iso())
    request = ReadRequest(url=url, document_ref=doi if exact_publisher else "",
                          expected_type=DocType.PAPER.value, max_chars=_MAX_CHARS,
                          source_id="S39" if exact_publisher else "")
    if exact_publisher:
        observation = OpenPaperMethodsConnector(transport=fetch).read(request, ctx)
    else:
        observation = DocumentReader(policy, transport=fetch).read(request, ctx)
    result.update(status=observation.status.value, error=util.public_event_text(observation.error, 300) or None)
    if not observation.documents:
        return result
    item = observation.documents[0]
    document = item.document
    access_level = document.access_level
    note = document.notes or ""
    if (not exact_publisher and document.locator_kind != "page" and access_level is AccessLevel.FULL_TEXT):
        # The generic reader can extract visible webpage text, which may be just an abstract.
        access_level = AccessLevel.ARTICLE_TEXT
        note = (f"{note} 已提取公开网页文本，完整论文正文仍待确认。").strip()
    result["document"] = {
        "title": util.public_event_text(document.title, 400),
        "url": util.redact_pii(document.url if exact_publisher else final_url),
        "access_level": access_level.value, "text": item.text,
        "doi": document.identifiers.get("doi") or None,
        "publish_date": document.publish_date, "note": util.public_event_text(note, 400) or None,
    }
    if not item.text and observation.status in (ObsStatus.OK, ObsStatus.PARTIAL):
        result.update(status="unknown_empty", error="未提取到可读的论文原件文本。")
    return result

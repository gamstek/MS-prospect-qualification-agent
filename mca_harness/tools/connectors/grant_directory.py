"""Discovery of Beijing grant notices through the commission's public search."""

from __future__ import annotations

import re
import time
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit, urlunsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..reader import strip_markup
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, SearchRequest, ToolResult, TransportError,
    build_item, classify_http_status, html_headers, make_result, source_status,
    urllib_transport,
)


SEARCH_URL = "https://kw.beijing.gov.cn/so/seek-app-api/search"
SOURCE_NAME = "北京市科学技术委员会、中关村科技园区管理委员会"
_SCOPE = "kw.beijing.gov.cn"
_ARTICLE_PATH = re.compile(r"/zwgk/(?:[a-zA-Z0-9_]+/)+\d{6}/t\d{8}_\d+\.s?html?")
_PROGRAM_MARKERS = ("北京", "中关村")
_NOTICE_MARKERS = ("立项", "资助决定", "资助名单", "资助公示", "经费公示", "验收公开")
SUPPORTED_FILTERS = ("project_title", "grant_program", "award_year", "author_name",
                     "institution", "origin_document_id")


def supports_grant_program(program: str) -> bool:
    return any(marker in util.norm_text(program or "") for marker in _PROGRAM_MARKERS)


class GrantDirectoryConnector(BaseConnector):
    """Locate official notice URLs. Award ownership and sums come from the original."""

    name = "search_records"
    connector_type = "grant_directory"

    def __init__(self, source_ids: tuple[str, ...] = ("S38",), *, transport=None,
                 timeout: float = 15.0) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = timeout

    def capability(self) -> dict[str, Any]:
        return {
            "tool": self.name, "connector": self.connector_type,
            "source_ids": list(self.source_ids), "automated": True,
            "access_level": AccessLevel.METADATA.value,
            "supports": {"entities": ["project"], "filters": list(SUPPORTED_FILTERS),
                         "fields": ["title", "url"], "per_source_limit": 20},
            "note": "北京市科委公开站内检索；命中后核原文同表行的题名、负责人、单位及经费。",
        }

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = (request.sources or self.source_ids)[0]
        project = util.norm_text(str(request.filters.get("project_title") or ""))
        program = util.norm_text(str(request.filters.get("grant_program") or ""))
        payload = request.to_dict()
        payload["discovery_routes"] = {source_id: {
            "provider": self.connector_type, "domain": _SCOPE, "query": project,
        }}
        if not project or not supports_grant_program(program):
            return self._failure(source_id, payload, ObsStatus.BLOCKED,
                                 "需要已核项目题名及北京市科委或中关村资助类别",
                                 "GRANT_DIRECTORY_SCOPE_UNSUPPORTED", request_count=0)

        limit = max(1, min(20, int(request.max_results or 10)))
        posted = {"siteCode": "1100000207", "appCode": "1100000207", "tabCode": "all",
                  "page": 1, "pageSize": limit, "qt": project}
        started = time.perf_counter()
        try:
            response = self.transport(HttpRequest(
                url=SEARCH_URL, method="POST", timeout=self.timeout,
                headers={**html_headers(), "Accept": "application/json",
                         "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
                body=urlencode(posted).encode("utf-8"), redirect_allowed=lambda _url: False))
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return self._failure(source_id, payload, status, f"科委站内检索 HTTP {response.status}",
                                     "GRANT_DIRECTORY_HTTP_ERROR")
            result = response.json()
            if not isinstance(result, Mapping) or result.get("ok") is not True:
                raise ValueError("站内检索返回错误")
            data = result.get("data")
            ranked = data.get("reranker") if isinstance(data, Mapping) else None
            rows = ranked.get("docs") if isinstance(ranked, Mapping) else None
            if not isinstance(rows, list):
                raise ValueError("缺少站内结果列表")
        except (OSError, TransportError, ValueError) as exc:
            return self._failure(source_id, payload, ObsStatus.DEGRADED,
                                 f"科委站内检索失败（{type(exc).__name__}）",
                                 "GRANT_DIRECTORY_UNAVAILABLE")

        items = []
        seen: set[str] = set()
        for rank, row in enumerate(rows, start=1):
            if not isinstance(row, Mapping):
                continue
            url = self._official_article_url(str(row.get("url") or ""))
            title = util.norm_text(strip_markup(str(row.get("titleO") or row.get("title") or "")))
            if (not url or url in seen or not any(marker in title for marker in _NOTICE_MARKERS)
                    or not any(marker in title for marker in ("项目", "课题"))):
                continue
            seen.add(url)
            items.append(build_item(
                title=title, url=url, publisher=SOURCE_NAME,
                source_id=source_id, source_family=_SCOPE,
                doc_type=DocType.PROJECT_RECORD, access_level=AccessLevel.METADATA,
                rank=rank, identifiers={
                    "discovery_domain": _SCOPE, "project_title": project,
                    "origin_document_id": str(request.filters.get("origin_document_id") or ""),
                },
            ))
            if len(items) >= limit:
                break
        status = ObsStatus.OK if items else ObsStatus.EMPTY
        latency_ms = int((time.perf_counter() - started) * 1000)
        return make_result(self.name, status, items=items, request=payload,
                           request_count=1, latency_ms=latency_ms,
                           per_source={source_id: source_status(source_id, status,
                                                                count=len(items), latency_ms=latency_ms)})

    @staticmethod
    def _official_article_url(value: str) -> str:
        try:
            parts = urlsplit(value)
            if (parts.scheme != "https" or parts.netloc != _SCOPE
                    or not _ARTICLE_PATH.fullmatch(parts.path)):
                return ""
        except ValueError:
            return ""
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

    def _failure(self, source_id: str, payload: dict[str, Any], status: ObsStatus,
                 message: str, reason: str, *, request_count: int = 1) -> ToolResult:
        return make_result(self.name, status, request=payload, error=message, stop_reason=reason,
                           request_count=request_count, per_source={source_id: source_status(
                               source_id, status, error=message, limited=status is ObsStatus.BLOCKED)})

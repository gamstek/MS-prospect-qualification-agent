"""Read-only discovery over CNINFO's public announcement search."""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlencode

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, SearchRequest, ToolResult, TransportError,
    build_item, classify_http_status, html_headers, make_result, source_status,
    urllib_transport,
)

SEARCH_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
ARCHIVE_URL = "https://static.cninfo.com.cn/"
ANNUAL_REPORT_TITLE = re.compile(r"(20\d{2})\s*(?:年\s*年度报告|年度报告|年\s*年报|年报)")
_ATTACHMENT_PATH = re.compile(r"^finalpage/(\d{4}-\d{2}-\d{2})/\d+\.pdf$", re.I)


class CninfoConnector(BaseConnector):
    name = "search_records"
    connector_type = "cninfo"

    def __init__(self, source_ids=("S11",), *, transport=None, timeout: float = 15.0) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = timeout

    def capability(self) -> dict:
        return {
            "tool": self.name, "connector": self.connector_type,
            "source_ids": list(self.source_ids), "automated": True,
            "access_level": AccessLevel.METADATA.value,
            "supports": {"entities": ["issuer"], "filters": ["stock_code", "cutoff_date"],
                         "fields": ["title", "adjunctUrl", "secCode"], "per_source_limit": 20},
            "note": "巨潮公开披露检索，命中后读公告附件原件",
        }

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = (request.sources or self.source_ids)[0]
        payload = request.to_dict()
        payload["discovery_routes"] = {source_id: {"provider": "cninfo", "domain": "cninfo.com.cn"}}
        entity = request.entity
        name = str(entity.get("canonical_name") or entity.get("legal_name") or "").strip()
        short_name = re.sub(r"(?:材料科技|集团)?(?:股份有限公司|有限责任公司|有限公司)$", "", name)
        stock_code = str((entity.get("attrs") or {}).get("stock_code") or "").split(".")[0]
        annual = bool(request.filters.get("annual_report")) or bool(
            re.search(r"(?<!半)年度报告|(?<!半)年报|\bannual report\b", request.query, re.I))
        year = ANNUAL_REPORT_TITLE.search(request.query)
        frozen_run = ctx.store.get_run(ctx.run_id) if ctx.store is not None and ctx.run_id else None
        cutoff_date = util.parse_date(getattr(frozen_run, "cutoff_date", None) or ctx.now)
        fiscal_year = year.group(1) if year else str(cutoff_date.year - 1) if cutoff_date else ""
        queries = [request.query]
        if annual:
            report_query = f"{fiscal_year}年年度报告" if fiscal_year else "年度报告"
            # The public full-text index can return nothing for a valid stock code.
            # Retry with the full publisher name, but still verify the same issuer code.
            queries = util.distinct_ordered(f"{issuer} {report_query}".strip()
                                           for issuer in (stock_code or short_name, name) if issuer)
            if not queries:
                queries = [report_query]
        route = payload["discovery_routes"][source_id]
        route["query"] = queries[0]
        route["searches"] = []
        limit = max(1, min(20, request.max_results))
        fields = {"pageNum": 1, "pageSize": limit, "column": "szse", "tabName": "fulltext",
                  "isHLtitle": "false"}
        if annual:
            fields["category"] = "category_ndbg_szsh;"
        if cutoff_date:
            start_year = max(cutoff_date.year - 3, 1900)
            if annual and fiscal_year:
                start_year = min(cutoff_date.year, int(fiscal_year) + 1)
            fields["seDate"] = f"{start_year}-01-01~{cutoff_date.isoformat()}"
        headers = {**html_headers(), "Accept": "application/json",
                   "Content-Type": "application/x-www-form-urlencoded"}
        items = []
        attempts = route["searches"]
        for query in queries:
            if attempts and ctx.reserve_request is not None and not ctx.reserve_request():
                return self._failure(source_id, payload, ObsStatus.UNKNOWN_EMPTY,
                                     "发行人全称复查因请求预算耗尽未执行", len(attempts),
                                     stop_reason="P_BUDGET_EXHAUSTED")
            attempts.append({"query": query})
            try:
                response = self.transport(HttpRequest(
                    SEARCH_URL, method="POST", headers=headers, timeout=self.timeout,
                    body=urlencode({**fields, "searchkey": query}).encode("utf-8"),
                    redirect_allowed=lambda _url: False))
                status = classify_http_status(response.status)
                if status is not ObsStatus.OK:
                    return self._failure(source_id, payload, status, f"巨潮披露检索 HTTP {response.status}", len(attempts))
                data = response.json()
                if not isinstance(data, Mapping) or "totalAnnouncement" not in data:
                    raise ValueError("响应缺少披露记录总数")
                records = data.get("announcements")
                if records is None and data["totalAnnouncement"] == 0:
                    records = []
                if not isinstance(records, list):
                    raise ValueError("响应缺少披露记录列表")
            except (OSError, ValueError, TransportError) as exc:
                return self._failure(source_id, payload, ObsStatus.DEGRADED,
                                     f"巨潮披露检索失败：{exc}", len(attempts))
            items = self._matching_items(records, source_id, stock_code=stock_code, short_name=short_name,
                                         cutoff_date=cutoff_date, annual=annual, fiscal_year=fiscal_year)
            attempts[-1].update(returned=len(records), count=len(items))
            if items:
                break
        status = ObsStatus.OK if items else ObsStatus.EMPTY
        return make_result(self.name, status, items=items, request=payload, request_count=len(attempts),
                           per_source={source_id: source_status(source_id, status, count=len(items))})

    @staticmethod
    def _matching_items(records: list, source_id: str, *, stock_code: str, short_name: str,
                        cutoff_date, annual: bool, fiscal_year: str) -> list:
        items = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            code = str(record.get("secCode") or "")
            title = util.norm_text(str(record.get("announcementTitle") or ""))
            issuer = util.norm_text(str(record.get("secName") or ""))
            if stock_code and stock_code != code:
                continue
            if not stock_code and short_name and not any(
                    short_name in value for value in (issuer, title)):
                continue
            path = str(record.get("adjunctUrl") or "").lstrip("/")
            archive = _ATTACHMENT_PATH.fullmatch(path)
            if not archive or not (date := util.iso_date(archive.group(1))):
                continue
            if cutoff_date and date > cutoff_date.isoformat():
                continue
            title_year = ANNUAL_REPORT_TITLE.search(title)
            is_annual = bool(title_year) and not any(
                word in title for word in ("摘要", "英文版", "取消", "更正公告"))
            if annual and (not is_annual or (fiscal_year and title_year.group(1) != fiscal_year)):
                continue
            items.append(build_item(
                title=title, url=ARCHIVE_URL + path, publisher=issuer or "巨潮资讯",
                source_id=source_id, source_family="cninfo.com.cn", publish_date=date,
                doc_type=DocType.ANNUAL_REPORT if is_annual else DocType.OTHER,
                access_level=AccessLevel.METADATA, rank=len(items) + 1,
                identifiers={"provider": "cninfo", "stock_code": code},
            ))
        return items

    def _failure(self, source_id: str, payload: dict[str, Any], status: ObsStatus,
                 error: str, requests: int, *, stop_reason: str | None = None) -> ToolResult:
        return make_result(self.name, status, request=payload, error=error, request_count=requests,
                           stop_reason=stop_reason,
                           per_source={source_id: source_status(
                               source_id, status, error=error, limited=status is ObsStatus.BLOCKED)})

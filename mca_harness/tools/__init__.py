"""工具层公开入口。

稳定的运行时接线：

```python
from mca_harness.tools import build_registry
registry = build_registry(config, policy, store, offline_only=True)
result = registry.execute(task, opportunity, entity, now=now)
store.record_observation(result.observation,
                         documents=list(result.documents),
                         texts=result.texts,
                         checkpoint=checkpoint)
```

``build_registry`` 按 ``config/sources`` 的 ``connector`` 字段装配全部默认连接器：
offline / openalex / crossref / paper_mcp / http_html / web_discovery / manual + read_document。
``offline_only=True`` 时检索一律走 offline 连接器，但 live 连接器仍注册进能力快照
（不会被调用、不会有网络请求）。
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from ..runtime.scheduling import Scheduling
from .base import (
    ALLOWED_ACTIONS,
    PAPER_CONNECTOR_TYPES,
    TOOL_READ_DOCUMENT,
    TOOL_SEARCH_PAPERS,
    TOOL_SEARCH_RECORDS,
    ConnectorContext,
    ExecutionResult,
    HttpRequest,
    HttpResponse,
    ReadRequest,
    SearchRequest,
    SourceStatus,
    ToolDocument,
    ToolResult,
    TransportError,
    aggregate_results,
    build_document,
    build_item,
    classify_http_status,
    combine_status,
    dedupe_items,
    fingerprint_text,
    make_result,
    scheduled_transport,
    source_family_for,
    urllib_transport,
)
from .connectors import (
    BaseConnector,
    Connector,
    CrossrefConnector,
    DocumentReader,
    DocumentReaderConnector,
    HttpHtmlConnector,
    ManualConnector,
    OfflineConnector,
    OpenAlexConnector,
    PaperMcpConnector,
    BochaSearchConnector,
    parse_mcp_command,
)
from .mcp_client import (
    CLIENT_NAME,
    PROTOCOL_VERSION,
    McpCallResult,
    McpStdioClient,
    McpToolInfo,
    McpTransportError,
)
from .registry import IDEMPOTENCY_KIND, ToolRegistry
from .connectors.cninfo import CninfoConnector
from .connectors.company_site import CompanySiteConnector
from .connectors.procurement import ChengezhaoProcurementConnector, ProcurementPublisherConnector
from .connectors.guangdong_trading import GuangdongPublicTradingConnector
from .connectors.grant_directory import GrantDirectoryConnector
from .connectors.open_paper_methods import OpenPaperMethodsConnector
from .connectors.institution_directory import InstitutionDirectoryConnector
from .web_search import make_provider
from .reader import (
    FixtureError,
    default_fixture_root,
    extract_document_text,
    extract_pdf_text,
    html_to_text,
    load_event,
    looks_like_challenge,
)

__all__ = [
    "ALLOWED_ACTIONS",
    "CLIENT_NAME",
    "BaseConnector",
    "Connector",
    "ConnectorContext",
    "CrossrefConnector",
    "DocumentReader",
    "DocumentReaderConnector",
    "ExecutionResult",
    "FixtureError",
    "HttpHtmlConnector",
    "HttpRequest",
    "HttpResponse",
    "IDEMPOTENCY_KIND",
    "ManualConnector",
    "McpCallResult",
    "McpStdioClient",
    "McpToolInfo",
    "McpTransportError",
    "OfflineConnector",
    "OpenAlexConnector",
    "PAPER_CONNECTOR_TYPES",
    "PROTOCOL_VERSION",
    "PaperMcpConnector",
    "ReadRequest",
    "SearchRequest",
    "SourceStatus",
    "TOOL_READ_DOCUMENT",
    "TOOL_SEARCH_PAPERS",
    "TOOL_SEARCH_RECORDS",
    "ToolDocument",
    "ToolRegistry",
    "ToolResult",
    "TransportError",
    "aggregate_results",
    "build_document",
    "build_item",
    "build_registry",
    "classify_http_status",
    "combine_status",
    "dedupe_items",
    "default_fixture_root",
    "extract_document_text",
    "extract_pdf_text",
    "fingerprint_text",
    "html_to_text",
    "load_event",
    "looks_like_challenge",
    "make_result",
    "parse_mcp_command",
    "source_family_for",
    "urllib_transport",
]

def _sources_by_connector(config) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    sources = getattr(config, "sources", None) or {}
    values = sources.values() if isinstance(sources, Mapping) else sources
    for source in values:
        connector = str(getattr(source, "connector", "") or "")
        if not connector:
            continue
        grouped.setdefault(connector, []).append(str(source.source_id))
    for ids in grouped.values():
        ids.sort()
    return grouped


def _offline_guard_transport(request):
    """离线模式给 live HTTP 连接器注入的传输桩：任何网络请求都直接失败。"""
    raise TransportError(f"offline_only 模式禁止访问网络: {request.url}")


def build_registry(config, policy, store, *, offline_only: bool = False,
                   fixture_root: str | Path | None = None,
                   transport=None,
                   mcp_command: list[str] | None = None,
                   mcp_client=None,
                   mcp_enabled: bool = True,
                   paper_mcp_sources: Sequence[str] = (),
                   sleep=time.sleep,
                   extra_connectors: Mapping[str, Any] | None = None, paper_archive=None,
                   scheduling: Scheduling | None = None) -> ToolRegistry:
    """装配本批默认连接器并返回 :class:`ToolRegistry`。

    * ``offline_only=True``：检索全部路由到 offline 连接器（fixtures 回放），
      不产生网络请求；live 连接器虽然注册进能力快照，但不会被调用，HTTP 传输被
      换成“一调用就报错”的守卫桩，MCP 客户端也不会被实例化/启动；
    * ``transport``：注入 HTTP 传输（测试用），默认 ``urllib_transport``；
    * ``mcp_command`` / ``mcp_client``：指定论文检索 MCP 入口或注入客户端（离线模式忽略）；
    * ``fixture_root``：夹具根目录，默认 ``fixtures/public_events``
      （可用环境变量 ``MCA_FIXTURES_DIR`` 覆盖）。
    """
    grouped = _sources_by_connector(config)
    connectors: dict[str, Any] = {}
    if offline_only:
        live_transport = transport or _offline_guard_transport
    else:
        live_transport = scheduled_transport(transport or urllib_transport)

    offline_sources = tuple(grouped.get("offline", ()))
    connectors["offline"] = OfflineConnector(
        fixture_root=fixture_root, source_ids=offline_sources)

    reader = DocumentReader(policy, offline_only=offline_only,
                            fixture_root=fixture_root,
                            transport=transport if offline_only else live_transport)
    connectors["read_document"] = DocumentReaderConnector(reader)

    connectors["openalex"] = OpenAlexConnector(
        source_ids=tuple(grouped.get("openalex", ())) or ("S03",),
        transport=live_transport)
    connectors["crossref"] = CrossrefConnector(
        source_ids=tuple(grouped.get("crossref", ())) or ("S04",),
        transport=live_transport)
    connectors["paper_mcp"] = PaperMcpConnector(
        source_ids=tuple(dict.fromkeys((*grouped.get("paper_mcp", ()), *paper_mcp_sources))),
        client=None if offline_only else mcp_client,
        command=None if offline_only else mcp_command,
        timeout=60.0,
        env={"OPENALEX_API_KEY": os.environ["MCA_OPENALEX_API_KEY"]}
        if os.environ.get("MCA_OPENALEX_API_KEY") else None,
        enabled=mcp_enabled and not offline_only)
    connectors["http_html"] = HttpHtmlConnector(
        source_ids=tuple(grouped.get("http_html", ())), reader=reader)
    if grouped.get("cninfo"):
        connectors["cninfo"] = CninfoConnector(
            source_ids=tuple(grouped["cninfo"]), transport=live_transport)
    if grouped.get("procurement_publisher"):
        connectors["procurement_publisher"] = ProcurementPublisherConnector(
            source_ids=tuple(grouped["procurement_publisher"]), transport=live_transport)
    if grouped.get("chengezhao_procurement"):
        connectors["chengezhao_procurement"] = ChengezhaoProcurementConnector(
            source_ids=tuple(grouped["chengezhao_procurement"]), transport=live_transport)
    if grouped.get("guangdong_public_trading"):
        connectors["guangdong_public_trading"] = GuangdongPublicTradingConnector(
            source_ids=tuple(grouped["guangdong_public_trading"]), transport=live_transport)
    if grouped.get("grant_directory"):
        connectors["grant_directory"] = GrantDirectoryConnector(
            source_ids=tuple(grouped["grant_directory"]), transport=live_transport)
    if grouped.get("open_paper_methods"):
        connectors["open_paper_methods"] = OpenPaperMethodsConnector(
            source_ids=tuple(grouped["open_paper_methods"]), transport=live_transport)
    web_provider = make_provider("bocha", transport=live_transport)
    if grouped.get("institution_directory"):
        connectors["institution_directory"] = InstitutionDirectoryConnector(
            source_ids=tuple(grouped["institution_directory"]), transport=live_transport, provider=web_provider)
    if grouped.get("company_site_directory"):
        connectors["company_site_directory"] = CompanySiteConnector(
            sources={sid: config.sources[sid] for sid in grouped["company_site_directory"]},
            transport=live_transport, provider=web_provider)
    if grouped.get("regional_projects"):
        from .connectors.regional_projects import RegionalProjectsConnector

        connectors["regional_projects"] = RegionalProjectsConnector(provider=web_provider, transport=live_transport)
    if grouped.get("shared_instrument"):
        from .connectors.shared_instrument import SharedInstrumentConnector

        connectors["shared_instrument"] = SharedInstrumentConnector(
            source_ids=tuple(grouped["shared_instrument"]), transport=live_transport, provider=web_provider)
    if grouped.get("lab_operations"):
        from .connectors.lab_operations import LabOperationsConnector

        connectors["lab_operations"] = LabOperationsConnector(
            source_ids=tuple(grouped["lab_operations"]), provider=web_provider)
    if grouped.get("project_trace"):
        from .connectors.project_trace import ProjectTraceConnector

        connectors["project_trace"] = ProjectTraceConnector(source_ids=tuple(grouped["project_trace"]),
                                                              provider=web_provider, transport=live_transport)
    if grouped.get("cnbm_procurement"):
        from .connectors.cnbm_procurement import CnbmProcurementConnector

        connectors["cnbm_procurement"] = CnbmProcurementConnector(source_ids=tuple(grouped["cnbm_procurement"]),
                                                                   transport=live_transport)
    if grouped.get("bocha"):
        connectors["bocha"] = BochaSearchConnector(
            source_ids=tuple(grouped.get("bocha", ())), provider=web_provider)
    scopes: dict[str, str] = {}
    settings: dict[str, dict] = {}
    manual_sources = tuple(grouped.get("manual", ()))
    discovery_sources = tuple(dict.fromkeys((*manual_sources, *grouped.get("web_discovery", ()))))
    if not offline_only and policy.permitted("public_search"):
        source_domains = {"S21": "ted.europa.eu", "S25": "zenodo.org"}
        for source_id in discovery_sources:
            source = config.sources[source_id]
            if source.access != "public_web":
                continue
            domain = source_domains.get(source_id) or (urlsplit(source.url).hostname or "").removeprefix("www.")
            if domain and policy.domain_allowed(f"https://{domain}/"):
                scopes[source_id] = domain
                settings[source_id] = dict(source.supports or {})
        if scopes:
            connectors["web_discovery"] = BochaSearchConnector(
                source_ids=tuple(scopes), provider=web_provider, scopes=scopes,
                settings=settings)
    connectors["manual"] = ManualConnector(
        source_ids=tuple(source_id for source_id in discovery_sources
                         if source_id not in scopes))
    if extra_connectors:
        for key, connector in extra_connectors.items():
            connectors[str(key)] = connector
    registry = ToolRegistry(config, policy, store, connectors, scheduling=scheduling,
                            offline_only=offline_only, sleep=sleep, paper_archive=paper_archive,
                            transport_accounting=not offline_only)
    if paper_mcp_sources and not offline_only:
        for source_id in paper_mcp_sources:
            registry._by_source[str(source_id)] = connectors["paper_mcp"]
    return registry

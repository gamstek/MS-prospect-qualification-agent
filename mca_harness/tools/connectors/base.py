"""连接器协议与公共基类。

契约见 ``docs/CONTRACTS.md`` §4.2：

```python
class Connector(Protocol):
    name: str                       # tool 名：search_papers / search_records / read_document
    source_ids: tuple[str, ...]     # 支持的 S 编号
    def capability(self) -> dict
    def search(self, request, ctx) -> ToolResult
    def read(self, request, ctx) -> ToolResult
```

设计约定：

* 一个连接器实例代表一个“来源适配器”，``name`` 是它实现的外部工具名；同名的多个
  适配器（如 OpenAlex 与 Crossref 都实现 ``search_papers``）可以同时注册，注册表按
  ``source_ids`` 把来源分派给适配器。
* 连接器**不抛异常给注册表**：任何传输/解析/权限问题都必须返回 degraded/blocked 观察。
* ``source_ids=()`` 表示连接器不按来源编号限定（例如 offline 夹具回放、通用读原件）。
"""

from __future__ import annotations

from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from ..base import (
    ConnectorContext,
    as_access_level,
    as_doc_type,
    HttpRequest,
    HttpResponse,
    ReadRequest,
    SearchRequest,
    SourceStatus,
    ToolDocument,
    ToolResult,
    TransportError,
    as_status,
    build_document,
    build_item,
    blocked_result,
    classify_http_status,
    declared_access_level,
    declared_doc_type,
    degraded_result,
    empty_result,
    html_headers,
    make_result,
    per_source_statuses,
    source_decl,
    source_family_for,
    source_status,
    urllib_transport,
)
from ...domain import ObsStatus

__all__ = [
    "BaseConnector",
    "as_access_level",
    "as_doc_type",
    "Connector",
    "ConnectorContext",
    "HttpRequest",
    "HttpResponse",
    "ReadRequest",
    "SearchRequest",
    "SourceStatus",
    "ToolDocument",
    "ToolResult",
    "TransportError",
    "build_document",
    "build_item",
    "blocked_for_sources",
    "classify_http_status",
    "declared_access_level",
    "declared_doc_type",
    "html_headers",
    "source_decl",
    "source_family_for",
    "source_status",
    "urllib_transport",
]


@runtime_checkable
class Connector(Protocol):
    """工具层承认的连接器接口（结构化协议，不要求继承）。"""

    name: str
    source_ids: tuple[str, ...]

    def capability(self) -> dict:
        ...

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        ...

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        ...


def blocked_for_sources(tool: str, source_ids: Sequence[str], error: str, *,
                        stop_reason: str | None = None,
                        request: Mapping[str, Any] | None = None,
                        limited: bool = True) -> ToolResult:
    """为一批来源构造“全部受限”的观察。"""
    per_source = per_source_statuses(source_ids, ObsStatus.BLOCKED, error=error, limited=limited)
    return blocked_result(tool, error, stop_reason=stop_reason, per_source=per_source,
                          request=request)


class BaseConnector:
    """连接器公共实现：能力声明 + 默认 blocked 的 search/read + 离线护栏。"""

    name: str = "search_records"
    source_ids: tuple[str, ...] = ()
    connector_type: str = "base"
    #: offline 夹具回放连接器可服务任意来源编号（注册表离线模式会把来源都交给它）
    serves_any_source: bool = False
    #: transport/cancellation capability flags; sync urllib connectors must say so
    transport: str = "sync"
    cancellable: bool = False
    supports_stream: bool = False
    timeout: float | None = None

    def __init__(self, *, name: str | None = None, source_ids: Sequence[str] | None = None) -> None:
        if name:
            self.name = str(name)
        if source_ids is not None:
            self.source_ids = tuple(str(s) for s in source_ids)

    # -- capability ------------------------------------------------------- #
    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "serves_any_source": bool(self.serves_any_source),
            "transport": self.transport,
            "cancellable": bool(self.cancellable),
            "supports_stream": bool(self.supports_stream),
            "timeout": self.timeout,
        }

    # -- guards ----------------------------------------------------------- #
    def offline_guard(self, request: Any, ctx: ConnectorContext) -> ToolResult | None:
        """离线模式下联网连接器返回 blocked，绝不发请求。"""
        if getattr(request, "offline_only", False) or getattr(ctx, "offline_only", False):
            sources = tuple(getattr(request, "sources", ()) or ()) or tuple(self.source_ids)
            return blocked_for_sources(
                self.name,
                sources,
                "offline_only 模式禁止访问网络来源",
                stop_reason="OFFLINE_ONLY",
                limited=True,
            )
        return None

    # -- default implementations ------------------------------------------ #
    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        return blocked_for_sources(
            self.name,
            tuple(request.sources or self.source_ids),
            f"连接器 {self.connector_type} 不提供检索入口",
            stop_reason="SEARCH_NOT_SUPPORTED",
        )

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        source_ids = (request.source_id,) if request.source_id else tuple(self.source_ids)
        return blocked_result(
            self.name,
            f"连接器 {self.connector_type} 不提供读原件入口",
            stop_reason="READ_NOT_SUPPORTED",
            per_source=per_source_statuses(source_ids, ObsStatus.BLOCKED, limited=True),
        )

    # -- convenience builders ---------------------------------------------- #
    def ok(self, *, items=(), per_source=None, documents=(), request=None,
           request_count: int = 1, stop_reason: str | None = None) -> ToolResult:
        return make_result(self.name, ObsStatus.OK, items=items, per_source=per_source,
                           documents=documents, request=request,
                           request_count=request_count, stop_reason=stop_reason)

    def empty(self, *, per_source=None, request=None, stop_reason=None) -> ToolResult:
        return empty_result(self.name, per_source=per_source, request=request,
                            stop_reason=stop_reason)

    def degraded(self, error: str, *, per_source=None, request=None,
                 stop_reason: str | None = None) -> ToolResult:
        return degraded_result(self.name, error, per_source=per_source, request=request,
                               stop_reason=stop_reason)

    def blocked(self, error: str, *, per_source=None, request=None,
                stop_reason: str | None = None) -> ToolResult:
        return blocked_result(self.name, error, per_source=per_source, request=request,
                              stop_reason=stop_reason)

    # -- classification helpers -------------------------------------------- #
    def _sources_of(self, request: SearchRequest) -> tuple[str, ...]:
        return tuple(request.sources or self.source_ids)

    def _per_source(self, source_id: str, status: Any, *, count: int = 0,
                    error: str | None = None) -> dict[str, SourceStatus]:
        return {source_id: SourceStatus(source_id=source_id, status=as_status(status).value,
                                        count=int(count), error=error,
                                        limited=as_status(status) is ObsStatus.BLOCKED)}

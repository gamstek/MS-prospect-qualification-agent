"""公开网页读取连接器（http_html）：只读公开页，不抓站内搜索。

契约见 ``docs/CONTRACTS.md`` §4.2：

* 只读公开页，设置 UA、超时、域白名单；
* 403/挑战 → ``blocked``；200 但无正文 → ``unknown_empty``；
* 无自动检索入口（``search`` 返回 blocked，指引改走 read/人工）。

具体抽取与状态映射复用 :class:`mca_harness.tools.reader.DocumentReader`，
保证 HTML 正文、指纹与可读层级口径只有一处实现。
"""

from __future__ import annotations

from typing import Any

from ...domain import ObsStatus
from ..reader import DocumentReader
from .base import (
    BaseConnector,
    ConnectorContext,
    ReadRequest,
    SearchRequest,
    ToolResult,
    blocked_result,
    per_source_statuses,
)


class HttpHtmlConnector(BaseConnector):
    """把公开网页读取暴露成 ``read_document`` 连接器。"""

    name = "read_document"
    connector_type = "http_html"

    def __init__(self, source_ids=(), *, reader: DocumentReader | None = None,
                 policy: Any = None, offline_only: bool = False, transport=None,
                 timeout: float = 20.0, name: str | None = None) -> None:
        super().__init__(name=name, source_ids=source_ids)
        self.reader = reader or DocumentReader(
            policy, offline_only=offline_only, transport=transport, timeout=timeout)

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

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        sources = tuple(request.sources or self.source_ids)
        return blocked_result(
            self.name,
            "http_html 连接器只支持读取已知公开页 URL，不提供站内检索；"
            "请先在人工/官方入口取得链接，再用 read_document 读取",
            stop_reason="SEARCH_NOT_SUPPORTED",
            per_source=per_source_statuses(sources, ObsStatus.BLOCKED, limited=True),
            request=request.to_dict(),
        )

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        return self.reader.read(request, ctx)


__all__ = ["HttpHtmlConnector"]

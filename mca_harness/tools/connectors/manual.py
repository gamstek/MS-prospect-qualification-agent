"""无自动通道连接器（manual）。

已登记的公开入口默认走博查定域发现；只有凭据缺失、域未放行或任务不适用时才会落到这里。
本连接器返回 ``blocked`` 并说明缺口与重试条件（``stop_reason="MANUAL_ONLY"`` 为兼容既有
报告保留），不伪造命中，也不把等待人工当作结论。
"""

from __future__ import annotations

from ...domain import ObsStatus
from .base import (
    BaseConnector,
    ConnectorContext,
    ReadRequest,
    SearchRequest,
    ToolResult,
    blocked_result,
    per_source_statuses,
)


class ManualConnector(BaseConnector):
    """无自动入口来源的人工复核指引。"""

    name = "search_records"
    connector_type = "manual"

    def __init__(self, source_ids=(), *, name: str | None = None,
                 resolver=None) -> None:
        super().__init__(name=name, source_ids=source_ids)
        self._resolver = resolver

    # -- capability ------------------------------------------------------- #
    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "manual_only": True,
            "supports": [],
            "note": "无可用自动通道；补齐凭据或授权后由 Agent 重试",
        }

    # -- guidance --------------------------------------------------------- #
    def _guidance(self, ctx: ConnectorContext, sources: tuple[str, ...]) -> str:
        config = getattr(ctx, "config", None)
        lines: list[str] = []
        for source_id in sources or self.source_ids:
            decl = None
            if self._resolver is not None:
                try:
                    decl = self._resolver(source_id)
                except Exception:
                    decl = None
            if decl is None and config is not None:
                try:
                    decl = config.source(source_id)
                except Exception:
                    decl = None
            if decl is not None:
                name = getattr(decl, "name", source_id)
                url = getattr(decl, "url", "")
                lines.append(f"{source_id} {name}：本批无可用自动通道，已记为缺口；"
                             "补齐凭据或授权后由 Agent 自动重试"
                             + (f"（入口 {url}）" if url else ""))
            else:
                lines.append(f"{source_id}：本批无可用自动通道，已记为缺口")
        return "；".join(lines)

    def _manual_result(self, ctx: ConnectorContext, sources: tuple[str, ...],
                       request: dict, tool_name: str) -> ToolResult:
        guidance = self._guidance(ctx, sources)
        per_source = per_source_statuses(sources or self.source_ids, ObsStatus.BLOCKED,
                                         error="no automatic channel", limited=True)
        return blocked_result(
            tool_name,
            "MANUAL_ONLY: " + guidance,
            stop_reason="MANUAL_ONLY",
            per_source=per_source,
            request=request,
        )

    # -- connector API ---------------------------------------------------- #
    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        return self._manual_result(ctx, tuple(request.sources or self.source_ids),
                                   request.to_dict(), self.name)

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        sources = (request.source_id,) if request.source_id else tuple(self.source_ids)
        return self._manual_result(ctx, sources, request.to_dict(), self.name)


__all__ = ["ManualConnector"]

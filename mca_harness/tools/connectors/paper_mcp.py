"""论文检索 MCP 客户端适配器。

契约见 ``docs/CONTRACTS.md`` §4.2：

* 包装 :class:`mca_harness.tools.mcp_client.McpStdioClient`，聚合检索使用
  ``search_papers``。Scholar 单源优先调用独立工具，保留上游原始失败状态。
* 客户端未配置时返回 ``blocked`` 且 ``stop_reason="MCP_NOT_CONFIGURED"``，
  不得抛未处理异常。
* 三层错误映射：``transport`` → degraded（可重试一次）；``jsonrpc`` / ``tool`` →
  blocked；``business``（payload 内分源 ``errors``）→ 有命中 partial、无命中 degraded。

配置方式（任一）：构造函数注入 ``client``/``client_factory``/``command``，
或环境变量 ``MCA_PAPER_MCP_COMMAND``（JSON 数组或空白分隔的命令）。
"""

from __future__ import annotations

import json
import os
import shlex
import threading
from pathlib import Path
from typing import Any, Mapping, Sequence

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ...errors import ToolError
from ...runtime.async_runtime import RunCancelled
from ...runtime.scheduling import DispatchDeadlineReached, dispatch_external
from ..mcp_client import McpStdioClient, McpTransportError
from .base import (
    BaseConnector,
    ConnectorContext,
    ReadRequest,
    SearchRequest,
    ToolResult,
    build_item,
    declared_access_level,
    make_result,
    per_source_statuses,
    source_family_for,
    source_status,
)
from .offline import _norm_lower

MCP_SEARCH_TOOL = "search_papers"
SCHOLAR_SEARCH_TOOL = "search_google_scholar"
BUNDLED_PAPER_MCP_ARGS = ("-m", "mca_harness.tools.paper_mcp_server")
# Scholar has its own client deadline apart from the general MCP deadline.
SCHOLAR_TIMEOUT_SECONDS = 45.0
PAPER_MCP_SOURCE_MAP = {"openalex": "S03", "crossref": "S04", "google_scholar": "S31", "arxiv": "S32"}


def parse_mcp_command(raw: str | None) -> list[str] | None:
    """解析 ``MCA_PAPER_MCP_COMMAND``：JSON 数组优先，其次 shell-like 拆分。"""
    if not raw or not str(raw).strip():
        return None
    text = str(raw).strip()
    if text.startswith("["):
        try:
            loaded = json.loads(text)
        except ValueError:
            loaded = None
        if isinstance(loaded, list) and loaded and all(isinstance(part, str) for part in loaded):
            return list(loaded)
    try:
        parts = shlex.split(text, posix=False)
    except ValueError:
        parts = text.split()
    return [part.strip('"') for part in parts if part.strip()] or None


def bundled_mcp_cwd(command: Sequence[str] | None) -> str | None:
    """Find the import root for the bundled module, including source checkouts."""
    if command and tuple(command[1:]) == BUNDLED_PAPER_MCP_ARGS:
        return str(Path(__file__).resolve().parents[3])
    return None


class PaperMcpConnector(BaseConnector):
    """把论文检索 MCP 的工具结果翻译成宿主观察。"""

    name = "search_papers"
    connector_type = "paper_mcp"
    transport = "stdio"

    def __init__(self, source_ids=(), *, client=None, client_factory=None,
                 command: list[str] | None = None, env: Mapping[str, str] | None = None,
                 cwd: str | None = None, timeout: float = 30.0,
                 source_map: Mapping[str, str] | None = None,
                 name: str | None = None, enabled: bool = True) -> None:
        super().__init__(name=name, source_ids=source_ids)
        self._client = client
        self._client_factory = client_factory
        self._owns_client = client is None
        self._enabled = enabled
        self._command = (list(command) if command else parse_mcp_command(
            os.environ.get("MCA_PAPER_MCP_COMMAND"))) if enabled else None
        self._env = dict(env or {})
        bundled_cwd = bundled_mcp_cwd(self._command)
        self._cwd = cwd or bundled_cwd
        self._provider = "mca_paper_mcp" if bundled_cwd else "paper_search_mcp"
        self._timeout = float(timeout)
        #: MCP 来源名 → 本项目 S 编号（用于逐源计数）
        self.source_map = {str(k).lower(): str(v) for k, v in
                           (source_map or PAPER_MCP_SOURCE_MAP).items()}
        self._call_lock = threading.Lock()
        self._tools: set[str] | None = None
        self._client_started = False

    # -- capability ------------------------------------------------------- #
    @property
    def configured(self) -> bool:
        return self._enabled and bool(self._client is not None or self._client_factory is not None
                                      or self._command)

    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "mcp_tool": MCP_SEARCH_TOOL,
            "scholar_tool": SCHOLAR_SEARCH_TOOL,
            "scholar_timeout": min(self._timeout, SCHOLAR_TIMEOUT_SECONDS),
            "configured": self.configured,
            "provider": self._provider,
            "timeout": self._timeout,
            "source_map": dict(self.source_map),
            "split": "MCP search_papers 统一签名；内部分源请求数不可见时按单次调用计",
        }

    # -- client lifecycle -------------------------------------------------- #
    def _ensure_client(self) -> Any:
        if self._client is not None:
            client = self._client
        elif self._client_factory is not None:
            client = self._client_factory()
            self._client = client
        elif self._command:
            self._client = McpStdioClient(
                self._command, env=self._env, cwd=self._cwd, timeout=self._timeout)
            client = self._client
        else:
            raise ToolError("MCP_NOT_CONFIGURED: 论文检索 MCP 未配置")
        if not self._client_started:
            starter = getattr(client, "start", None)
            if callable(starter):
                starter()
            initializer = getattr(client, "initialize", None)
            if callable(initializer):
                initializer()
            self._client_started = True
        if self._tools is None:
            lister = getattr(client, "list_tools", None)
            if callable(lister):
                try:
                    tools = lister()
                    self._tools = {str(getattr(tool, "name", tool)) for tool in tools}
                except ToolError:
                    raise
                except Exception:
                    self._tools = None
        return client

    def close(self) -> None:
        client, self._client = self._client, None
        self._client_started = False
        self._tools = None
        if client is not None:
            closer = getattr(client, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # pragma: no cover - defensive
                    pass

    # -- search ------------------------------------------------------------ #
    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        if getattr(ctx, "offline_only", False) or getattr(request, "offline_only", False):
            return self.blocked(
                "offline_only 模式禁止调用 MCP 来源", stop_reason="OFFLINE_ONLY",
                per_source=per_source_statuses(tuple(request.sources or self.source_ids),
                                               ObsStatus.BLOCKED, limited=True),
            )
        sources = tuple(request.sources or self.source_ids)
        if not self.configured:
            message = ("本批关闭 paper-search MCP" if not self._enabled else
                       "paper-search MCP 未配置 stdio 入口（MCA_PAPER_MCP_COMMAND）")
            return self.blocked(
                message, stop_reason="MCP_NOT_CONFIGURED" if self._enabled else "MCP_DISABLED",
                per_source=per_source_statuses(sources, ObsStatus.BLOCKED, limited=True),
                request=self._request_audit(request),
            )
        arguments = self._arguments(request, ctx)
        scholar = len(sources) == 1 and self._mcp_source_name(sources[0]) == "google_scholar"
        tool = MCP_SEARCH_TOOL
        timeout = None
        try:
            with self._call_lock:
                try:
                    client = self._ensure_client()
                except McpTransportError:
                    if self._owns_client:
                        self.close()
                    raise
                if scholar and self._tools is not None and SCHOLAR_SEARCH_TOOL in self._tools:
                    tool = SCHOLAR_SEARCH_TOOL
                    arguments = {"query": arguments["query"],
                                 "max_results": min(arguments["max_results_per_source"], 10)}
                if self._tools is not None and tool not in self._tools:
                    raise ToolError(f"MCP_TOOL_MISSING: 服务端未声明 {tool}")
                if scholar and isinstance(client, McpStdioClient):
                    timeout = min(self._timeout, SCHOLAR_TIMEOUT_SECONDS)

                def send(remaining: float | None) -> Any:
                    allowed = timeout
                    if remaining is not None and isinstance(client, McpStdioClient):
                        allowed = min(allowed or self._timeout, remaining)
                    if allowed is not None:
                        return client.call_tool(tool, arguments, timeout=allowed)
                    return client.call_tool(tool, arguments)

                upstreams = {"S03": "api.openalex.org", "S04": "api.crossref.org",
                             "S31": "scholar.google.com", "S32": "export.arxiv.org"}
                origin = (upstreams.get(sources[0], "paper-mcp")
                          if len(sources) == 1 else "paper-mcp")
                raw_result = dispatch_external(origin, send)
                if (self._owns_client and isinstance(client, McpStdioClient)
                        and getattr(raw_result, "error_layer", "") == "transport"):
                    # A real transport failure can kill the stdio process. The
                    # next source must get a new session instead of a dead pipe.
                    self.close()
        except (DispatchDeadlineReached, RunCancelled):
            raise
        except McpTransportError as exc:
            return self._failed(request, sources, "degraded", str(exc), "MCP_TRANSPORT")
        except ToolError as exc:
            return self._failed(request, sources, "blocked", str(exc), "MCP_TOOL_ERROR")
        except Exception as exc:  # pragma: no cover - defensive
            return self._failed(request, sources, "degraded",
                                f"MCP 调用异常: {exc}", "MCP_TRANSPORT")
        ok = bool(getattr(raw_result, "ok", False))
        layer = str(getattr(raw_result, "error_layer", "") or "")
        error = getattr(raw_result, "error", None)
        payload = getattr(raw_result, "payload", None) or {}
        if scholar:
            if isinstance(payload, Mapping) and isinstance(payload.get("result"), Mapping):
                payload = payload["result"]
            source_errors = payload.get("errors") if isinstance(payload, Mapping) else None
            scholar_error = source_errors.get("google_scholar") if isinstance(source_errors, Mapping) else None
            if not ok or scholar_error:
                return self._scholar_failure(request, sources, str(scholar_error or error or "未知错误"),
                                             layer, tool, timeout)
        if not ok:
            if layer == "transport":
                return self._failed(request, sources, "degraded",
                                    f"MCP transport: {error}", "MCP_TRANSPORT")
            if layer == "jsonrpc":
                return self._failed(request, sources, "blocked",
                                    f"MCP JSON-RPC error: {error}", "MCP_JSONRPC_ERROR")
            return self._failed(request, sources, "blocked",
                                f"MCP tool error: {error}", "MCP_TOOL_ERROR")
        return self._parse_payload(request, payload, layer, error, ctx,
                                   query=arguments["query"], tool=tool, timeout=timeout)

    def _arguments(self, request: SearchRequest, ctx: ConnectorContext) -> dict:
        try:
            per_source = max(1, int(request.max_results or 10))
        except (TypeError, ValueError):
            per_source = 10
        arguments: dict[str, Any] = {
            "query": request.query or "",
            "max_results_per_source": min(per_source, 50),
        }
        mcp_sources = [self._mcp_source_name(source_id) for source_id in request.sources]
        mcp_sources = [name for name in mcp_sources if name]
        arguments["sources"] = ",".join(mcp_sources) if mcp_sources else "all"
        author = str(request.filters.get("author_name") or "").strip()
        if (mcp_sources == ["arxiv"] and author.isascii() and len(author.split()) > 1
                and all(c.isalpha() or c in " .-'" for c in author) and "au:" not in arguments["query"]):
            arguments["query"] = f'au:"{author}"'
            run = ctx.store.get_run(ctx.run_id) if ctx.store is not None and ctx.run_id else None
            cutoff = util.parse_date(getattr(run, "cutoff_date", None) or ctx.now)
            if cutoff is not None and ctx.config is not None:
                start = util.window_start(cutoff, ctx.config.thresholds.default_window_months)
                arguments["query"] += f" AND submittedDate:[{start:%Y%m%d}0000 TO {cutoff:%Y%m%d}2359]"
        if request.year:
            arguments["year"] = str(request.year)
        return arguments

    def _request_audit(self, request: SearchRequest, *, query: str | None = None,
                       tool: str = MCP_SEARCH_TOOL, timeout: float | None = None) -> dict:
        payload = request.to_dict()
        payload["discovery_routes"] = {
            source_id: {"provider": self._provider, "platform": self._mcp_source_name(source_id),
                        "tool": tool, "query": query if query is not None else request.query,
                        **({"timeout_seconds": timeout} if timeout is not None else {})}
            for source_id in request.sources or self.source_ids
        }
        return payload

    def _mcp_source_name(self, source_id: str) -> str:
        for name, mapped in self.source_map.items():
            if mapped == source_id:
                return name
        return ""

    # -- payload parsing --------------------------------------------------- #
    def _parse_payload(self, request: SearchRequest, payload: Any, layer: str,
                       error: str | None, ctx: ConnectorContext, *, query: str,
                       tool: str = MCP_SEARCH_TOOL, timeout: float | None = None) -> ToolResult:
        if isinstance(payload, Mapping) and isinstance(payload.get("result"), Mapping):
            payload = payload["result"]
        papers = []
        source_results: Mapping[str, Any] = {}
        business_errors: list[str] = []
        source_errors: dict[str, str] = {}
        if isinstance(payload, Mapping):
            papers = payload.get("papers") or payload.get("items") or []
            raw_source_results = payload.get("source_results")
            if isinstance(raw_source_results, Mapping):
                source_results = raw_source_results
            raw_errors = payload.get("errors")
            if isinstance(raw_errors, Mapping):
                source_errors = {_norm_lower(str(key)): str(value) for key, value in raw_errors.items()}
                business_errors = [f"{key}: {value}" for key, value in source_errors.items()]
            elif isinstance(raw_errors, (list, tuple)):
                business_errors = [str(value) for value in raw_errors]
        if not isinstance(papers, (list, tuple)):
            papers = []
        items = []
        source_counts: dict[str, int] = {}
        for rank, paper in enumerate(papers, start=1):
            if not isinstance(paper, Mapping):
                continue
            item = self._parse_paper(paper, rank, request, ctx)
            if item is None:
                continue
            items.append(item)
            source_counts[item.source_id] = source_counts.get(item.source_id, 0) + 1
        sources = tuple(request.sources or self.source_ids)
        requested = sources or tuple(sorted(source_counts))
        per_source = {}
        request_audit = self._request_audit(request, query=query, tool=tool, timeout=timeout)
        for source_id in requested:
            count = source_counts.get(source_id, 0)
            backend = self._mcp_source_name(source_id)
            if backend in source_errors:
                per_source[source_id] = source_status(source_id, ObsStatus.DEGRADED,
                                                      count=count, error=source_errors[backend])
            elif count:
                per_source[source_id] = source_status(source_id, ObsStatus.OK, count=count)
            elif backend == "google_scholar":
                per_source[source_id] = source_status(
                    source_id, ObsStatus.UNKNOWN_EMPTY,
                    error="Google Scholar MCP 返回 0 条，缺少可确认的无结果标志")
            else:
                per_source[source_id] = source_status(source_id, ObsStatus.EMPTY, count=0)
        for mcp_name, count in source_results.items():
            source_id = self.source_map.get(_norm_lower(str(mcp_name)), "")
            if not source_id or source_id in per_source:
                continue
            per_source[source_id] = source_status(
                source_id,
                ObsStatus.OK if int(count or 0) > 0 else ObsStatus.EMPTY,
                count=int(count or 0),
            )
        error_text = "; ".join(business_errors) if business_errors else (error or None)
        if items:
            if business_errors:
                return self.ok(
                    items=items, per_source=per_source, request=request_audit,
                    error=error_text)
            return self.ok(items=items, per_source=per_source, request=request_audit)
        if business_errors:
            return self.degraded(
                "MCP 返回业务错误且无命中: " + "; ".join(business_errors),
                per_source=per_source, request=request_audit,
                stop_reason="MCP_BUSINESS_ERROR")
        if any(status.status == ObsStatus.UNKNOWN_EMPTY.value for status in per_source.values()):
            return make_result(self.name, ObsStatus.UNKNOWN_EMPTY, per_source=per_source,
                               request=request_audit)
        return self.empty(per_source=per_source, request=request_audit)

    def _parse_paper(self, paper: Mapping[str, Any], rank: int,
                     request: SearchRequest, ctx: ConnectorContext) -> Any:
        title = str(paper.get("title") or paper.get("name") or "").strip()
        if not title:
            return None
        doi = str(paper.get("doi") or paper.get("DOI") or "").strip()
        url = str(paper.get("url") or paper.get("link") or paper.get("pdf_url") or "")
        if util.domain_of(url) in {"arxiv.org", "www.arxiv.org"} and url.startswith("http://"):
            url = "https://" + url.removeprefix("http://")
        if not url and doi:
            url = f"https://doi.org/{doi}"
        publisher = str(
            paper.get("publisher") or paper.get("journal") or paper.get("venue")
            or paper.get("source") or ""
        )
        date = (paper.get("published_date") or paper.get("publication_date")
                or paper.get("date") or paper.get("year"))
        abstract = str(paper.get("abstract") or paper.get("summary") or "")
        mcp_source = _norm_lower(str(paper.get("source") or paper.get("platform") or ""))
        source_id = self.source_map.get(mcp_source, "")
        if not source_id:
            request_sources = [sid for sid in request.sources if sid in self.source_ids]
            source_id = request_sources[0] if request_sources else (
                self.source_ids[0] if self.source_ids else "")
        declared = declared_access_level(ctx, source_id, default=AccessLevel.ABSTRACT)
        authors = paper.get("authors")
        if isinstance(authors, str):
            authors = [part.strip() for part in authors.split(",") if part.strip()]
        if not isinstance(authors, list):
            authors = []
        identifiers = {"doi": doi, "source": mcp_source}
        for key in ("paper_id", "pmid", "pmcid", "arxiv_id", "url"):
            if paper.get(key):
                identifiers[key] = paper.get(key)
        return build_item(
            title=title,
            url=url,
            publisher=publisher,
            source_id=source_id,
            source_family=source_family_for(doi=doi, url=url, title=title),
            publish_date=date,
            event_date=date,
            doc_type=DocType.PAPER,
            access_level=declared,
            snippet=util.clip(abstract, 320) if abstract else "",
            rank=rank,
            identifiers=identifiers,
            raw={
                "source": mcp_source,
                "authors": [str(author) for author in authors[:20]],
                "abstract": abstract[:4000],
                "year": paper.get("year"),
            },
        )

    # -- failure helpers --------------------------------------------------- #
    def _scholar_failure(self, request: SearchRequest, sources: tuple[str, ...], error: str,
                         layer: str, tool: str, timeout: float | None) -> ToolResult:
        status = ObsStatus.DEGRADED
        detail = error.lower()
        if any(word in detail for word in ("captcha", "consent", "cooling down", "http 403", "http 429")):
            status, reason = ObsStatus.BLOCKED, "MCP_SCHOLAR_RESTRICTED"
        elif "scholar_session_redirect" in detail:
            reason = "MCP_SCHOLAR_SESSION_REDIRECT"
        elif layer == "timeout" or "timed out" in detail or "timeout" in detail:
            reason = "MCP_SCHOLAR_TIMEOUT"
        elif layer == "jsonrpc":
            status, reason = ObsStatus.BLOCKED, "MCP_JSONRPC_ERROR"
        else:
            reason = "MCP_SCHOLAR_UNAVAILABLE"
        detail = util.clip(util.redact_pii(error), 320)
        result = make_result(self.name, status, error=detail, stop_reason=reason,
                             per_source=per_source_statuses(sources, status, error=detail,
                                                            limited=status is ObsStatus.BLOCKED),
                             request=self._request_audit(request, tool=tool, timeout=timeout))
        result.retry_allowed = False
        return result

    def _failed(self, request: SearchRequest, sources: tuple[str, ...], status: str,
                error: str, stop_reason: str) -> ToolResult:
        try:
            mapped = ObsStatus(status)
        except ValueError:
            mapped = ObsStatus.DEGRADED
        per_source = per_source_statuses(
            sources or self.source_ids, mapped, error=error,
            limited=mapped is ObsStatus.BLOCKED)
        if mapped is ObsStatus.BLOCKED:
            return self.blocked(error, per_source=per_source,
                                request=self._request_audit(request), stop_reason=stop_reason)
        return self.degraded(error, per_source=per_source, request=self._request_audit(request),
                             stop_reason=stop_reason)

    # -- read -------------------------------------------------------------- #
    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        source_ids = (request.source_id,) if request.source_id else tuple(self.source_ids)
        return self.blocked(
            "论文检索 MCP 通道只用于学术发现（search_papers）；读原件请用 read_document "
            "或登记的公开 URL/DOI 页面",
            stop_reason="READ_NOT_SUPPORTED",
            per_source=per_source_statuses(source_ids, ObsStatus.BLOCKED, limited=True),
            request=request.to_dict(),
        )


__all__ = ["MCP_SEARCH_TOOL", "PaperMcpConnector", "parse_mcp_command"]

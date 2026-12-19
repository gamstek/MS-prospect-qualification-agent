"""工具层共享数据结构、状态映射与小型构造/聚合工具。

契约见 ``docs/CONTRACTS.md`` §4.1–§4.3。核心约束：

* 观察状态只有 ``ok / empty / unknown_empty / partial / degraded / blocked`` 六种，
  由 :func:`combine_status` 从逐来源状态确定性地聚合；**连接器异常必须映射为
  degraded/blocked，绝不能折叠成 empty**。
* 原件版本按内容寻址：``document_id = make_id("D", run_id, content_fingerprint)``。
* 本模块不读墙钟：需要时间戳时由调用方（注册表）传入 ``now``。
"""

from __future__ import annotations

import dataclasses
import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote, urlsplit

from .. import util
from ..domain import (
    AccessLevel,
    DocType,
    DocumentVersion,
    ObsStatus,
    ObservationItem,
    ToolObservation,
    to_jsonable,
)
from ..errors import ToolError

# --------------------------------------------------------------------------- #
# tool names
# --------------------------------------------------------------------------- #
TOOL_SEARCH_PAPERS = "search_papers"
TOOL_SEARCH_RECORDS = "search_records"
TOOL_READ_DOCUMENT = "read_document"

#: 来源适配器类型（``config/sources`` 的 connector 字段）中属于“学术文献”的一类。
PAPER_CONNECTOR_TYPES: frozenset[str] = frozenset({"openalex", "crossref", "paper_mcp", "open_paper_methods"})

#: 工具层可以接受的动作（动作白名单）。
ALLOWED_ACTIONS: frozenset[str] = frozenset({"search", "read"})

DEFAULT_USER_AGENT = "mca-harness/1.0 (+https://localhost; public-data research tooling)"

_HEALTHY = frozenset({ObsStatus.OK.value, ObsStatus.EMPTY.value})
_FAILED = frozenset({ObsStatus.DEGRADED.value, ObsStatus.BLOCKED.value, ObsStatus.UNKNOWN_EMPTY.value})


class TransportError(ToolError):
    """底层网络/传输失败（超时、连接被重置、DNS 等）。

    归属 ``ToolError``；连接器必须把它映射成 ``degraded`` 观察，而不是空结果。
    """

    code = "E_TRANSPORT"


# --------------------------------------------------------------------------- #
# request / response records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SourceStatus:
    """一个来源在本次观察中的实际状态（写入 ``per_source``）。"""

    source_id: str
    status: str
    count: int = 0
    error: str | None = None
    limited: bool = False
    latency_ms: int = 0

    def to_dict(self) -> dict:
        return {
            "source_id": self.source_id,
            "status": str(self.status),
            "count": int(self.count),
            "error": self.error,
            "limited": bool(self.limited),
            "latency_ms": int(self.latency_ms),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceStatus":
        return cls(
            source_id=str(data.get("source_id", "")),
            status=str(data.get("status", ObsStatus.DEGRADED.value)),
            count=int(data.get("count", 0) or 0),
            error=data.get("error"),
            limited=bool(data.get("limited", False)),
            latency_ms=int(data.get("latency_ms", 0) or 0),
        )


@dataclass
class SearchRequest:
    """一次结构化检索请求（传给连接器；注册表按来源逐条分派）。"""

    query: str
    track: str = "both"
    sources: tuple[str, ...] = ()
    max_results: int = 10
    year: str = ""
    filters: dict = field(default_factory=dict)
    entity: dict = field(default_factory=dict)
    opportunity: dict = field(default_factory=dict)
    offline_only: bool = False
    card_id: str = ""

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "track": self.track,
            "sources": list(self.sources),
            "max_results": int(self.max_results),
            "year": self.year,
            "filters": to_jsonable(self.filters),
            "offline_only": bool(self.offline_only),
        }

    def for_source(self, source_id: str, *, max_results: int | None = None) -> "SearchRequest":
        """返回只查一个来源的副本（逐来源分派用）。"""
        return dataclasses.replace(
            self,
            sources=(source_id,),
            max_results=int(self.max_results if max_results is None else max_results),
        )


@dataclass
class ReadRequest:
    """一次读原件请求。``fixture_id`` 用于离线夹具回放。"""

    url: str = ""
    document_ref: str = ""
    fixture_id: str = ""
    expected_type: str = "html"
    max_chars: int = 20000
    source_id: str = ""
    attachment_parent_id: str = ""
    project_scope: dict = field(default_factory=dict)
    #: 发现层给出的归属层级（named_group_lead / institution_lead），随原件落到
    #: DocumentVersion.identifiers，供核验层区分"本人线索"与"单位线索"。
    candidate_scope: str = ""
    inventory_scope: dict = field(default_factory=dict)
    lab_attachment_hints: bool = False

    def to_dict(self) -> dict:
        payload = {
            "url": self.url,
            "document_ref": self.document_ref,
            "fixture_id": self.fixture_id,
            "expected_type": self.expected_type,
            "max_chars": int(self.max_chars),
            "source_id": self.source_id,
        }
        if self.candidate_scope:
            payload["candidate_scope"] = self.candidate_scope
        if self.attachment_parent_id:
            payload["attachment_parent_id"] = self.attachment_parent_id
        if self.project_scope:
            payload["project_scope"] = to_jsonable(self.project_scope)
        if self.inventory_scope:
            payload["inventory_scope"] = to_jsonable(self.inventory_scope)
        if self.lab_attachment_hints:
            payload["lab_attachment_hints"] = True
        return payload


@dataclass
class ToolDocument:
    """连接器返回的原件版本与其正文（正文由账本持久化）。"""

    document: DocumentVersion
    text: str = ""

    def to_dict(self) -> dict:
        return {"document": self.document.to_dict(), "text": self.text}


@dataclass
class ToolResult:
    """一个连接器（或一次工具调用）返回的完整观察。"""

    tool: str
    status: ObsStatus
    items: list[ObservationItem] = field(default_factory=list)
    per_source: dict[str, SourceStatus] = field(default_factory=dict)
    documents: list[ToolDocument] = field(default_factory=list)
    request: dict = field(default_factory=dict)
    error: str | None = None
    latency_ms: int = 0
    request_count: int = 1
    stop_reason: str | None = None
    retry_allowed: bool = True

    def __post_init__(self) -> None:
        self.status = as_status(self.status)
        if not isinstance(self.items, list):
            self.items = list(self.items)
        if not isinstance(self.documents, list):
            self.documents = list(self.documents)

    # -- helpers ---------------------------------------------------------- #
    @property
    def item_count(self) -> int:
        return len(self.items)

    @property
    def document_map(self) -> dict[str, str]:
        return {d.document.document_id: d.text for d in self.documents}

    def to_dict(self) -> dict:
        return {
            "tool": self.tool,
            "status": self.status.value,
            "items": [i.to_dict() for i in self.items],
            "per_source": {k: v.to_dict() for k, v in self.per_source.items()},
            "documents": [d.to_dict() for d in self.documents],
            "request": to_jsonable(self.request),
            "error": self.error,
            "latency_ms": int(self.latency_ms),
            "request_count": int(self.request_count),
            "stop_reason": self.stop_reason,
        }


@dataclass
class ExecutionResult:
    """注册表执行一次任务后交给运行时的结果。"""

    observation: ToolObservation
    documents: tuple[DocumentVersion, ...] = ()
    texts: dict[str, str] = field(default_factory=dict)


@dataclass
class ConnectorContext:
    """连接器可见的宿主编排上下文（凭证/白名单留在宿主侧）。"""

    config: Any = None
    policy: Any = None
    store: Any = None
    now: str = ""
    run_id: str = ""
    offline_only: bool = False
    # Extra requests issued by a connector after the registry charges the first one.
    reserve_request: Callable[[], bool] | None = None


# --------------------------------------------------------------------------- #
# enum / status helpers
# --------------------------------------------------------------------------- #
def as_status(value: Any) -> ObsStatus:
    """把字符串/枚举统一成 :class:`ObsStatus`。未知值按 degraded 处理。"""
    if isinstance(value, ObsStatus):
        return value
    try:
        return ObsStatus(str(value))
    except ValueError:
        return ObsStatus.DEGRADED


def as_access_level(value: Any, default: AccessLevel = AccessLevel.METADATA) -> AccessLevel:
    if isinstance(value, AccessLevel):
        return value
    try:
        return AccessLevel(str(value))
    except ValueError:
        return default


def as_doc_type(value: Any, default: DocType = DocType.OTHER) -> DocType:
    if isinstance(value, DocType):
        return value
    try:
        return DocType(str(value))
    except ValueError:
        return default


def combine_status(per_source: Mapping[str, SourceStatus | Mapping[str, Any]],
                   *, item_count: int) -> ObsStatus:
    """由逐来源状态 + 实际条目数确定性聚合总观察状态。

    规则（契约 §4.1 的六态语义）：

    * 所有来源都健康（ok/empty）：有 ok 来源（声明成功，即使 0 条）或有条目 → ``ok``；
      全部 empty 且零条目 → ``empty``（明确零命中）。
    * 至少一个来源健康、至少一个失败：有 ok 来源或条目 → ``partial``；
      否则零条目 → ``unknown_empty``（无法区分“真零命中”与“失败源里可能有”）。
    * 没有健康来源：全 blocked → ``blocked``；有 degraded 且无 blocked → ``degraded``；
      只有 unknown_empty → ``unknown_empty``；混合 blocked/degraded → ``blocked``。
    * 没有来源（空 per_source）→ ``blocked``（没有可调用来源本身是受限）。
    """
    statuses: list[str] = []
    for key, value in per_source.items():
        if isinstance(value, SourceStatus):
            statuses.append(str(value.status))
        elif isinstance(value, Mapping):
            statuses.append(str(value.get("status", ObsStatus.DEGRADED.value)))
        else:
            statuses.append(str(getattr(value, "status", ObsStatus.DEGRADED.value)))
    if not statuses:
        return ObsStatus.BLOCKED
    healthy = [s for s in statuses if s in _HEALTHY]
    claimed_ok = any(s == ObsStatus.OK.value for s in healthy)
    if len(healthy) == len(statuses):
        return ObsStatus.OK if (item_count > 0 or claimed_ok) else ObsStatus.EMPTY
    if healthy:
        return ObsStatus.PARTIAL if (item_count > 0 or claimed_ok) else ObsStatus.UNKNOWN_EMPTY
    if any(s == ObsStatus.BLOCKED.value for s in statuses):
        return ObsStatus.BLOCKED
    if any(s == ObsStatus.DEGRADED.value for s in statuses):
        return ObsStatus.DEGRADED
    if any(s == ObsStatus.UNKNOWN_EMPTY.value for s in statuses):
        return ObsStatus.UNKNOWN_EMPTY
    # 未知状态串：按降级处理，绝不当作 empty
    return ObsStatus.DEGRADED


def summarize_errors(per_source: Mapping[str, SourceStatus | Mapping[str, Any]],
                     limit: int = 4) -> str | None:
    """把逐来源错误压成一行审计文本。"""
    parts: list[str] = []
    for source_id, value in per_source.items():
        if isinstance(value, SourceStatus):
            error = value.error
        elif isinstance(value, Mapping):
            error = value.get("error")
        else:
            error = getattr(value, "error", None)
        if error:
            parts.append(f"{source_id}: {error}")
        if len(parts) >= limit:
            break
    return "; ".join(parts) if parts else None


def stop_reason_for(status: ObsStatus) -> str | None:
    """总状态 → 默认停止理由码（策略/预算原因由注册表另行覆盖）。"""
    from ..domain import RC

    if status is ObsStatus.BLOCKED:
        return RC.S_ACCESS_BLOCKED
    if status is ObsStatus.DEGRADED:
        return RC.S_TOOL_FAILED
    return None


def retryable(result: ToolResult) -> bool:
    """仅 ``degraded`` 观察允许有界重试一次。"""
    return result.retry_allowed and as_status(result.status) is ObsStatus.DEGRADED


# --------------------------------------------------------------------------- #
# HTTP helpers (only the standard library; tests inject their own transport)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HttpRequest:
    url: str
    method: str = "GET"
    headers: Mapping[str, str] = field(default_factory=dict)
    timeout: float = 20.0
    body: bytes = b""
    redirect_allowed: Callable[[str], bool] | None = None
    max_body_bytes: int | None = None
    search_provider: str = ""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    url: str = ""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def content_type(self) -> str:
        for key, value in self.headers.items():
            if str(key).lower() == "content-type":
                return str(value)
        return ""

    def json(self) -> Any:
        try:
            return json.loads(self.text)
        except (TypeError, ValueError) as exc:
            raise TransportError(f"invalid JSON response from {self.url or 'source'}: {exc}") from exc


class _RestrictedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed: Callable[[str], bool]) -> None:
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allowed(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_wire_url(url: str) -> str:
    """Encode raw path and query characters for HTTP without re-encoding existing escapes."""
    parts = urlsplit(url)
    path = quote(parts.path, safe="/:@!$&'()*+,;=%")
    query = quote(parts.query, safe="/?:@!$&'()*+,;=%[]")
    if (path, query) == (parts.path, parts.query):
        return url
    return parts._replace(path=path, query=query).geturl()


def _compatible_ssl_context() -> ssl.SSLContext:
    """Create a verified SSL context compatible with legacy university/gov TLS gateways.

    Keeps full certificate and hostname verification enabled while allowing
    legacy renegotiation and non-standard TLS EOF (common on OpenSSL 3.0+).
    """
    ctx = ssl.create_default_context()
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0x80)
    return ctx


def _is_tls_compat_error(exc: BaseException) -> bool:
    text = str(exc)
    reason = getattr(exc, "reason", None)
    combined = f"{text} {reason or ''}"
    return (
        isinstance(exc, ssl.SSLEOFError)
        or isinstance(reason, ssl.SSLEOFError)
        or "UNEXPECTED_EOF_WHILE_READING" in combined
        or "UNSAFE_LEGACY_RENEGOTIATION_DISABLED" in combined
    )


def urllib_transport(request: HttpRequest) -> HttpResponse:
    """标准库 GET 实现。HTTP 错误码作为响应返回，网络层错误抛 TransportError。"""
    wire_url = _http_wire_url(request.url)
    req = urllib.request.Request(
        wire_url,
        data=request.body or None,
        method=request.method or "GET",
        headers=dict(request.headers),
    )

    def _open(context: ssl.SSLContext | None = None):
        handlers: list[urllib.request.BaseHandler] = []
        if request.redirect_allowed is not None:
            handlers.append(_RestrictedRedirect(request.redirect_allowed))
        if context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=context))
        if handlers:
            return urllib.request.build_opener(*handlers).open(req, timeout=float(request.timeout))
        return urllib.request.urlopen(req, timeout=float(request.timeout))

    for attempt in range(2):
        context = _compatible_ssl_context() if attempt else None
        try:
            with _open(context) as resp:
                body = (resp.read() if request.max_body_bytes is None
                        else resp.read(request.max_body_bytes + 1))
                final_url = getattr(resp, "geturl", lambda: wire_url)()
                return HttpResponse(
                    status=int(getattr(resp, "status", 200) or 200),
                    body=body,
                    headers={str(k).lower(): str(v) for k, v in resp.headers.items()},
                    url=request.url if final_url == wire_url else final_url,
                )
        except urllib.error.HTTPError as exc:
            try:
                body = (exc.read() if request.max_body_bytes is None
                        else exc.read(request.max_body_bytes + 1)) or b""
            except Exception:  # pragma: no cover - defensive
                body = b""
            return HttpResponse(
                status=int(exc.code),
                body=body,
                headers={str(k).lower(): str(v) for k, v in (exc.headers or {}).items()},
                url=request.url,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == 0 and wire_url.startswith("https://") and _is_tls_compat_error(exc):
                continue
            raise TransportError(f"request failed: {request.url}: {exc}") from exc
    raise TransportError(f"request failed: {request.url}")


def scheduled_transport(
    transport: Callable[[HttpRequest], HttpResponse],
) -> Callable[[HttpRequest], HttpResponse]:
    """Apply host capacity and deadline at an actual connector HTTP call."""
    from ..runtime.scheduling import dispatch_external

    def request_with_slot(request: HttpRequest) -> HttpResponse:
        def send(remaining: float | None) -> HttpResponse:
            if remaining is not None:
                request_timeout = max(0.001, min(float(request.timeout), remaining))
                return transport(dataclasses.replace(request, timeout=request_timeout))
            return transport(request)

        return dispatch_external(urlsplit(request.url).hostname or "unknown", send,
                                 search_provider=request.search_provider)

    return request_with_slot


def html_headers() -> dict[str, str]:
    return {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }


def classify_http_status(status: int) -> ObsStatus:
    """HTTP 状态 → 观察状态的统一映射（契约 §4.2）。"""
    code = int(status)
    if 200 <= code < 300:
        return ObsStatus.OK
    if code in (401, 403, 407):
        return ObsStatus.BLOCKED
    if code == 429:
        return ObsStatus.DEGRADED
    if code >= 500:
        return ObsStatus.DEGRADED
    if 400 <= code < 500:
        return ObsStatus.BLOCKED
    return ObsStatus.DEGRADED


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #
def source_status(source_id: str, status: Any, *, count: int = 0, error: str | None = None,
                  limited: bool = False, latency_ms: int = 0) -> SourceStatus:
    if isinstance(status, ObsStatus):
        status_value = status.value
    else:
        try:
            status_value = ObsStatus(str(status)).value
        except ValueError:
            status_value = ObsStatus.DEGRADED.value
    return SourceStatus(source_id=source_id, status=status_value, count=int(count),
                        error=error, limited=bool(limited), latency_ms=int(latency_ms))


def per_source_statuses(source_ids: Iterable[str], status: Any, *, error: str | None = None,
                        count: int = 0, limited: bool = False) -> dict[str, SourceStatus]:
    return {sid: source_status(sid, status, count=count, error=error, limited=limited)
            for sid in source_ids}


def make_result(tool: str, status: Any, *, items: Iterable[ObservationItem] = (),
                per_source: Mapping[str, SourceStatus] | None = None,
                documents: Iterable[ToolDocument] = (),
                request: Mapping[str, Any] | None = None, error: str | None = None,
                latency_ms: int = 0, request_count: int = 1,
                stop_reason: str | None = None) -> ToolResult:
    return ToolResult(
        tool=str(tool),
        status=as_status(status),
        items=list(items),
        per_source=dict(per_source or {}),
        documents=list(documents),
        request=dict(request or {}),
        error=error,
        latency_ms=int(latency_ms),
        request_count=int(request_count),
        stop_reason=stop_reason,
    )


def blocked_result(tool: str, error: str, *, stop_reason: str | None = None,
                   per_source: Mapping[str, SourceStatus] | None = None,
                   request: Mapping[str, Any] | None = None) -> ToolResult:
    """受限观察：没有发出（或不允许发出）请求，绝不记成 empty。"""
    return make_result(tool, ObsStatus.BLOCKED, error=error, stop_reason=stop_reason,
                       per_source=per_source, request=request, request_count=0)


def degraded_result(tool: str, error: str, *, per_source: Mapping[str, SourceStatus] | None = None,
                    request: Mapping[str, Any] | None = None,
                    stop_reason: str | None = None) -> ToolResult:
    return make_result(tool, ObsStatus.DEGRADED, error=error, stop_reason=stop_reason,
                       per_source=per_source, request=request)


def empty_result(tool: str, *, per_source: Mapping[str, SourceStatus] | None = None,
                 request: Mapping[str, Any] | None = None,
                 stop_reason: str | None = None) -> ToolResult:
    return make_result(tool, ObsStatus.EMPTY, per_source=per_source, request=request,
                       stop_reason=stop_reason)


def build_item(*, title: str, url: str = "", publisher: str = "", source_id: str = "",
               source_family: str = "", publish_date: Any = None, event_date: Any = None,
               doc_type: Any = DocType.OTHER, access_level: Any = AccessLevel.METADATA,
               snippet: str = "", rank: int = 0, identifiers: Mapping[str, Any] | None = None,
               raw: Mapping[str, Any] | None = None, item_id: str = "") -> ObservationItem:
    doc_value = as_doc_type(doc_type)
    access_value = as_access_level(access_level)
    if not item_id:
        item_id = util.make_id(
            "I", source_id, util.url_key(url) or "", util.norm_text(title), str(rank)
        )
    return ObservationItem(
        item_id=item_id,
        title=util.norm_text(title),
        url=url or "",
        publisher=publisher or "",
        source_id=source_id or "",
        source_family=source_family or "",
        publish_date=util.iso_date(publish_date),
        event_date=util.iso_date(event_date),
        doc_type=doc_value.value,
        access_level=access_value.value,
        snippet=snippet or "",
        rank=int(rank),
        identifiers=dict(identifiers or {}),
        raw=dict(raw or {}),
    )


def fingerprint_text(text: str) -> str:
    """正文内容指纹：规范空白后取 sha256（同文转载共享一个指纹）。"""
    return util.sha256_text(util.norm_text(text or ""))


def build_document(*, run_id: str, source_id: str, url: str = "", text: str = "",
                   publisher: str = "", title: str = "", doc_type: Any = DocType.OTHER,
                   source_family: str = "", publish_date: Any = None, event_date: Any = None,
                   fiscal_year: str | None = None, fetched_at: str = "",
                   access_level: Any = AccessLevel.METADATA, locator_kind: str = "none",
                   snapshot_path: str = "", language: str = "zh",
                   parent_document_id: str | None = None,
                   related_document_ids: Sequence[str] = (),
                   version_label: str = "", notes: str = "",
                   identifiers: Mapping[str, Any] | None = None,
                   raw: Mapping[str, Any] | None = None,
                   fingerprint: str | None = None) -> DocumentVersion:
    """构造内容寻址的 ``DocumentVersion``（document_id=make_id("D", run_id, fingerprint)）。"""
    fp = fingerprint if fingerprint is not None else (
        fingerprint_text(text) if text else util.short_hash(f"{source_id}|{util.url_key(url)}|{title}", 64)
    )
    document_id = util.make_id("D", run_id, fp)
    return DocumentVersion(
        document_id=document_id,
        run_id=run_id,
        source_id=source_id or "",
        url=url or "",
        publisher=publisher or "",
        title=title or "",
        doc_type=as_doc_type(doc_type),
        source_family=source_family or "",
        publish_date=util.iso_date(publish_date),
        event_date=util.iso_date(event_date),
        fiscal_year=fiscal_year,
        fetched_at=fetched_at or "",
        content_fingerprint=fp,
        access_level=as_access_level(access_level),
        locator_kind=locator_kind or "none",
        snapshot_path=snapshot_path or "",
        text_chars=len(text or ""),
        language=language or "zh",
        identifiers=dict(identifiers or {}),
        raw=dict(raw or {}),
        parent_document_id=parent_document_id,
        related_document_ids=tuple(related_document_ids or ()),
        version_label=version_label or "",
        notes=notes or "",
    )


def finalize_documents(documents: Iterable[ToolDocument], *, run_id: str, now: str,
                       fallback_source_id: str = "") -> list[ToolDocument]:
    """补齐连接器可能遗漏的字段（run_id/fetched_at/指纹/document_id）。"""
    out: list[ToolDocument] = []
    for tool_doc in documents:
        doc = tool_doc.document
        text = tool_doc.text or ""
        changed = False
        if not doc.run_id and run_id:
            doc.run_id = run_id
            changed = True
        if not doc.fetched_at and now:
            doc.fetched_at = now
            changed = True
        if not doc.source_id and fallback_source_id:
            doc.source_id = fallback_source_id
            changed = True
        if not doc.content_fingerprint:
            doc.content_fingerprint = fingerprint_text(text) if text else util.short_hash(
                f"{doc.source_id}|{util.url_key(doc.url)}|{doc.title}", 64)
            changed = True
        if not doc.document_id:
            doc.document_id = util.make_id("D", doc.run_id, doc.content_fingerprint)
            changed = True
        if not doc.text_chars:
            doc.text_chars = len(text)
            changed = True
        if changed:
            doc = dataclasses.replace(doc)
        out.append(ToolDocument(document=doc, text=text))
    return out


def item_identity(item: ObservationItem) -> tuple:
    """观察条目的去重键：同来源同 URL（或同来源同标题+日期）只保留一次。"""
    key = util.url_key(item.url or "")
    if key:
        return (item.source_id, key)
    return (item.source_id, util.norm_for_match(item.title), item.publish_date or "")


def dedupe_items(items: Iterable[ObservationItem]) -> list[ObservationItem]:
    seen: set[tuple] = set()
    out: list[ObservationItem] = []
    for item in items:
        key = item_identity(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def dedupe_documents(documents: Iterable[ToolDocument]) -> list[ToolDocument]:
    """同一 document_id（内容定址）只保留一份正文与版本。"""
    by_id: dict[str, ToolDocument] = {}
    order: list[str] = []
    for tool_doc in documents:
        doc_id = tool_doc.document.document_id
        if doc_id not in by_id:
            by_id[doc_id] = tool_doc
            order.append(doc_id)
        elif not by_id[doc_id].text and tool_doc.text:
            by_id[doc_id] = ToolDocument(document=by_id[doc_id].document, text=tool_doc.text)
    return [by_id[doc_id] for doc_id in order]


class AnchorLinkParser(HTMLParser):
    """Minimal ``<a>`` link collector yielding ``(attributes, inner_text)`` pairs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[dict[str, str], str]] = []
        self._attrs: dict[str, str] | None = None
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._attrs = {k: (v or "") for k, v in attrs}
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._attrs is not None:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._attrs is not None:
            self.links.append((self._attrs, "".join(self._chunks)))
            self._attrs = None
            self._chunks = []


def extract_anchor_links(html: str) -> list[tuple[dict[str, str], str]]:
    """Extract ``(attributes, inner_text)`` pairs for all ``<a>`` elements in ``html``."""
    parser = AnchorLinkParser()
    parser.feed(html)
    parser.close()
    return parser.links


def aggregate_results(tool: str, results: Sequence[ToolResult], *,
                      request: Mapping[str, Any] | None = None) -> ToolResult:
    """把逐来源的连接器结果合并成一个总 ``ToolResult``。

    异常/失败信息保留在 ``per_source`` 与 ``error`` 里，不会被折叠成 empty。
    """
    items: list[ObservationItem] = []
    per_source: dict[str, SourceStatus] = {}
    documents: list[ToolDocument] = []
    errors: list[str] = []
    request_count = 0
    latency_ms = 0
    stop_reasons: list[str] = []
    for result in results:
        items.extend(result.items)
        documents.extend(result.documents)
        request_count += int(result.request_count)
        latency_ms += int(result.latency_ms)
        if result.error:
            errors.append(result.error)
        if result.stop_reason:
            stop_reasons.append(str(result.stop_reason))
        for source_id, status in result.per_source.items():
            per_source[source_id] = status
        if not result.per_source:
            # 保留没有 per_source 的连接器结果错误
            per_source[result.tool or tool] = source_status(
                result.tool or tool, result.status, count=len(result.items),
                error=result.error, limited=result.status is ObsStatus.BLOCKED,
                latency_ms=result.latency_ms)
    items = dedupe_items(items)
    status = combine_status(per_source, item_count=len(items))
    stop_reason = stop_reasons[0] if stop_reasons else stop_reason_for(status)
    return ToolResult(
        tool=tool,
        status=status,
        items=items,
        per_source=per_source,
        documents=dedupe_documents(documents),
        request=dict(request or {}),
        error="; ".join(errors) if errors else None,
        latency_ms=latency_ms,
        request_count=max(0, request_count),
        stop_reason=stop_reason,
    )


# --------------------------------------------------------------------------- #
# source declarations
# --------------------------------------------------------------------------- #
def source_decl(ctx: ConnectorContext, source_id: str) -> Any | None:
    """返回 ``config.sources[source_id]`` 声明（未知来源返回 None，不抛异常）。"""
    if not source_id:
        return None
    config = getattr(ctx, "config", None)
    if config is None:
        return None
    try:
        return config.source(source_id)
    except Exception:
        return None


def declared_access_level(ctx: ConnectorContext, source_id: str,
                          default: AccessLevel = AccessLevel.METADATA) -> AccessLevel:
    decl = source_decl(ctx, source_id)
    if decl is None:
        return default
    return as_access_level(getattr(decl, "access_level", None), default)


def declared_doc_type(ctx: ConnectorContext, source_id: str,
                      default: DocType = DocType.OTHER) -> DocType:
    decl = source_decl(ctx, source_id)
    doc_types = list(getattr(decl, "doc_types", ()) or ()) if decl is not None else []
    for value in doc_types:
        try:
            return DocType(str(value))
        except ValueError:
            continue
    return default


def source_family_for(*, doi: str = "", url: str = "", title: str = "",
                      event_id: str = "") -> str:
    """同一原始事件应得到同一 family（DOI 优先，其次事件/URL 域名+标题）。"""
    if doi:
        return f"doi:{doi.strip().lower()}"
    if event_id:
        return f"event:{event_id}"
    host = util.domain_of(url) or "unknown"
    slug = util.safe_name(util.norm_text(title), 40) if title else "untitled"
    return f"{host}:{slug}"


__all__ = [
    "ALLOWED_ACTIONS",
    "AnchorLinkParser",
    "DEFAULT_USER_AGENT",
    "ExecutionResult",
    "HttpRequest",
    "HttpResponse",
    "PAPER_CONNECTOR_TYPES",
    "ReadRequest",
    "SourceStatus",
    "SearchRequest",
    "TOOL_READ_DOCUMENT",
    "TOOL_SEARCH_PAPERS",
    "TOOL_SEARCH_RECORDS",
    "ToolDocument",
    "ToolResult",
    "TransportError",
    "aggregate_results",
    "as_access_level",
    "as_doc_type",
    "as_status",
    "blocked_result",
    "build_document",
    "build_item",
    "classify_http_status",
    "combine_status",
    "declared_access_level",
    "declared_doc_type",
    "dedupe_documents",
    "dedupe_items",
    "degraded_result",
    "empty_result",
    "extract_anchor_links",
    "finalize_documents",
    "fingerprint_text",
    "html_headers",
    "item_identity",
    "make_result",
    "per_source_statuses",
    "retryable",
    "source_decl",
    "source_family_for",
    "source_status",
    "stop_reason_for",
    "summarize_errors",
    "urllib_transport",
]

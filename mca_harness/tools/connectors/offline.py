"""离线公共记录连接器：``fixtures/public_events/<event_id>/`` 回放。

契约见 ``docs/CONTRACTS.md`` §4.2 与 §8，以及 Lead 的运行时接线约定：

* 夹具根目录默认 ``<repo>/fixtures/public_events``，可用环境变量
  ``MCA_FIXTURES_DIR`` 覆盖；测试可注入 ``fixture_root``。
* 按 ``query`` 词与 ``meta.keywords / title / entities`` 匹配（也看正文前段），
  命中返回 ``ObservationItem``（``url/title`` 取 meta；``raw`` 携带
  ``document_id`` 与 ``claims.json`` 的 claims 列表）和 ``ToolDocument``
  （正文 ``text.txt``），``DocumentVersion`` 内容寻址且字段取 meta。
* **卡片—来源一致性**：请求指定 ``sources`` 时只在该来源自己的夹具里检索
  （``meta.source_id ∈ request.sources``），没有夹具的来源记 ``empty``；
  只有 ``query`` 与 ``request.sources`` 都为空时才回退到“该实体可命中的全部夹具”。
* 请求携带 entity/opportunity 主体信息时，夹具必须命中主体 token（实体名或
  meta 内项目/标包号，项目号优先）；没有任何主体信息时才退回通用关键词匹配。
* 状态：有命中 ``ok``；夹具集合可读且明确无匹配 ``empty``；夹具缺失/不可读
  ``degraded``——绝不把读取失败折叠成空结果。
* ``read`` 支持按 ``fixture_id`` / ``document_ref``（event_id）/ ``url`` 命中夹具。
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any, Mapping

from ... import util
from ...domain import ObsStatus, ObservationItem
from .base import (
    BaseConnector,
    ConnectorContext,
    ReadRequest,
    SearchRequest,
    SourceStatus,
    ToolDocument,
    ToolResult,
    blocked_result,
    make_result,
    source_status,
)
from ..reader import (
    FixtureError,
    fixture_document,
    fixture_fingerprint,
    fixture_item,
    fixture_source_id,
    iter_event_dirs,
    load_event,
    resolve_fixture_root,
)

#: 匹配正文时只看前段，避免长报告仅因远端偶合命中。
_TEXT_MATCH_CHARS = 8000

_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]*|[\u3400-\u4dbf\u4e00-\u9fff]+")

#: 查询里常见的虚词/模板词，不参与匹配（避免“请/查询/资料”等噪声）。
_STOP_TERMS = frozenset(
    {
        "查", "查找", "查询", "检索", "搜索", "资料", "信息", "公开", "相关", "通知", "公告",
        "https", "http", "www", "com", "cn", "org", "and", "or", "the", "of", "for", "with",
        "in", "on", "to", "a", "an",
    }
)


def _norm_lower(text: str) -> str:
    return util.norm_for_match(text).lower()


_PROJECT_TOKEN_RE = re.compile(r"[A-Z]{2,8}[-－—_][A-Z0-9][A-Z0-9\-－—_/.]{3,}")

#: 可由请求 entity/opportunity 携带的项目/标包号字段。
_PROJECT_KEYS = (
    "project_ref", "project_id", "project_no", "project_code", "tender_id",
    "tender_no", "bid_id", "notice_id", "package_no", "lot", "contract_no",
)

#: 夹具 meta 中可能直接出现项目/标包号的字段。
_META_PROJECT_KEYS = _PROJECT_KEYS + ("project_number", "bid_no", "tender_number")


def tokenize_query(query: str) -> list[str]:
    """把中文/英文查询拆成可匹配词，去重且保持顺序。"""
    terms: list[str] = []
    seen: set[str] = set()
    for raw in _TOKEN.findall(query or ""):
        term = _norm_lower(raw)
        if not term or term in _STOP_TERMS or len(term) < 2:
            continue
        if term in seen:
            continue
        seen.add(term)
        terms.append(term)
    # 长中文串拆出 2 字片段作为补充召回（完整串仍优先计分）
    extras: list[str] = []
    for term in list(terms):
        if len(term) >= 5 and _CJK_RUN.fullmatch(term):
            for index in range(0, len(term) - 1, 2):
                piece = term[index: index + 2]
                if piece not in seen and piece not in _STOP_TERMS:
                    seen.add(piece)
                    extras.append(piece)
    return terms + extras


def _as_mapping(value: Any) -> dict:
    if isinstance(value, Mapping):
        return dict(value)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            return dict(to_dict())
        except Exception:  # pragma: no cover - defensive
            return {}
    return {}


def request_subject(request: SearchRequest) -> dict:
    """收集请求的主体信息：名称/单位（entity+opportunity）与项目/标包号。

    Lead 集成要求：请求携带主体时，夹具必须命中主体 token 才返回；只有完全
    没有主体信息时才退回通用关键词匹配。
    """
    entity = _as_mapping(getattr(request, "entity", None))
    opportunity = _as_mapping(getattr(request, "opportunity", None))
    raw_names: list[str] = []
    for source in (entity, opportunity):
        for key in ("canonical_name", "primary_unit", "group_name",
                    "execution_unit", "legal_name", "buyer", "name"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                raw_names.append(value.strip())
    for alias in entity.get("aliases") or []:
        if isinstance(alias, str) and alias.strip():
            raw_names.append(alias.strip())
    raw_projects: list[str] = []
    for source in (entity, opportunity):
        for key in _PROJECT_KEYS:
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                raw_projects.append(value.strip())
    query = str(getattr(request, "query", "") or "")
    names = _unique_terms(raw_names)
    projects = _unique_terms(raw_projects)
    blob = _norm_lower(" ".join(raw_names + raw_projects + [query]))
    return {
        "names": names,
        "projects": projects,
        "query": query,
        "query_blob": _norm_lower(query),
        "blob": blob,
        "present": bool(names or projects),
    }


def _unique_terms(values: list[str]) -> list[str]:
    terms: list[str] = []
    for value in values:
        term = _norm_lower(value)
        if len(term) < 2 or term in terms:
            continue
        terms.append(term)
    return terms


def event_project_tokens(event: Mapping[str, Any]) -> list[str]:
    """从夹具 meta/正文中提取项目号、标包号等强标识（如 OITC-G260571611）。"""
    meta: Mapping[str, Any] = event.get("meta") or {}
    raw: list[str] = []
    for key in _META_PROJECT_KEYS:
        value = meta.get(key)
        if value:
            raw.append(str(value))
    blobs = [
        str(meta.get("title") or ""),
        str(meta.get("notes") or ""),
        str(meta.get("source_family") or ""),
    ]
    keywords = meta.get("keywords") or []
    blobs.extend(str(keyword) for keyword in keywords if keyword)
    blobs.append(str(event.get("text") or "")[:2000])
    for blob in blobs:
        raw.extend(_PROJECT_TOKEN_RE.findall(blob))
    tokens: list[str] = []
    for token in raw:
        normalized = _norm_lower(token).strip(".,;:()[]（）【】")
        if len(normalized) >= 6 and normalized not in tokens:
            tokens.append(normalized)
    return tokens


def _subject_name_hits(event: Mapping[str, Any], subject: dict) -> list[str]:
    names = event.get("_entity_names_norm") or []
    hits: list[str] = []
    blob = subject["blob"]
    for name in names:
        if not name or len(name) < 2:
            continue
        if name in blob:
            hits.append(name)
            continue
        # 反向包含：主体名更长时（如执行单元含单位名）或实体规范名含主体简称
        if any(len(term) >= 4 and term in name for term in subject["names"]):
            hits.append(name)
    return hits


def _subject_project_hits(event: Mapping[str, Any], subject: dict) -> list[str]:
    blob = subject["blob"]
    hits: list[str] = []
    for token in event.get("_project_tokens") or []:
        if token and token in blob:
            hits.append(token)
    return hits


def _score_event(event: Mapping[str, Any], terms: list[str],
                 subject: dict) -> tuple[float, bool]:
    """返回 ``(score, matched)``。

    有主体信息：必须命中 ``meta.entities[].name`` 或 meta 内项目/标包号才返回
    （项目号优先计更高分）；无主体信息：退回标题/关键词/正文的通用匹配。
    """
    title = event.get("_title_norm", "")
    keywords = event.get("_keywords_norm", "")
    entities = event.get("_entities_norm", "")
    text = event.get("_text_norm", "")
    score = 0.0
    strong_hits = 0
    text_hits = 0
    for term in terms:
        if term and term in title:
            score += 3.0
            strong_hits += 1
        elif term and term in keywords:
            score += 2.0
            strong_hits += 1
        elif term and term in entities:
            score += 2.0
            strong_hits += 1
        elif term and term in text:
            score += 1.0
            text_hits += 1
    if subject["present"]:
        project_hits = _subject_project_hits(event, subject)
        name_hits = _subject_name_hits(event, subject)
        if not project_hits and not name_hits:
            return 0.0, False
        # 项目号/标包号是精确定位标识，优先于名称命中
        score += 10.0 * len(project_hits) + 5.0 * len(name_hits)
        return score, True
    return score, bool(strong_hits or text_hits >= 2)



class OfflineConnector(BaseConnector):
    """在公共事件夹具上做确定性回放检索/读原件。"""

    name = "search_records"
    connector_type = "offline"
    serves_any_source = True

    def __init__(self, fixture_root: str | Path | None = None, *,
                 name: str | None = None, source_ids=()) -> None:
        super().__init__(name=name, source_ids=source_ids)
        self.fixture_root = fixture_root
        self._cache_lock = threading.Lock()
        self._cache: dict[str, tuple[tuple, list[dict], list[str]]] = {}

    # -- capability ------------------------------------------------------- #
    def capability(self) -> dict:
        root = self.root
        events, errors = self._scan()
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "serves_any_source": True,
            "fixture_root": str(root),
            "fixture_exists": root.is_dir(),
            "events": len(events),
            "errors": errors,
            "offline": True,
        }

    @property
    def root(self) -> Path:
        return resolve_fixture_root(self.fixture_root)

    # -- fixture loading -------------------------------------------------- #
    def _signature(self, root: Path) -> tuple:
        def mtime(path: Path) -> int:
            try:
                return path.stat().st_mtime_ns
            except OSError:
                return -1

        try:
            parts = []
            for event_dir in sorted(p for p in root.iterdir() if p.is_dir()):
                parts.append((
                    event_dir.name,
                    mtime(event_dir / "meta.json"),
                    mtime(event_dir / "text.txt"),
                    mtime(event_dir / "claims.json"),
                ))
            return tuple(parts)
        except OSError:
            return ()

    def _scan(self) -> tuple[list[dict], list[str]]:
        root = self.root
        if not root.is_dir():
            return [], [f"夹具根目录不存在: {root}"]
        signature = self._signature(root)
        key = str(root)
        with self._cache_lock:
            cached = self._cache.get(key)
            if cached is not None and cached[0] == signature:
                return cached[1], cached[2]
        events: list[dict] = []
        errors: list[str] = []
        for event_dir in iter_event_dirs(root):
            try:
                event = load_event(event_dir)
            except FixtureError as exc:
                errors.append(str(exc))
                continue
            self._prepare_event(event)
            events.append(event)
        with self._cache_lock:
            self._cache[key] = (signature, events, errors)
        return events, errors

    @staticmethod
    def _prepare_event(event: dict) -> None:
        meta: Mapping[str, Any] = event.get("meta") or {}
        title = str(meta.get("title") or "")
        keywords = meta.get("keywords") or []
        if isinstance(keywords, str):
            keywords = [keywords]
        entity_names = [
            str(item.get("name") or "") for item in (meta.get("entities") or [])
            if isinstance(item, Mapping)
        ]
        event["_title_norm"] = _norm_lower(title)
        event["_keywords_norm"] = _norm_lower(" ".join(str(k) for k in keywords))
        event["_entities_norm"] = _norm_lower(" ".join(entity_names))
        event["_entity_names_norm"] = _unique_terms(entity_names)
        event["_project_tokens"] = event_project_tokens(event)
        event["_text_norm"] = _norm_lower(str(event.get("text") or "")[:_TEXT_MATCH_CHARS])

    # -- search ----------------------------------------------------------- #
    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        root = self.root
        events, errors = self._scan()
        if not root.is_dir():
            return self.degraded(
                f"公共记录夹具不可用: {root}",
                per_source=self._per_source_map(request.sources, ObsStatus.DEGRADED,
                                                error="fixtures root missing"),
                request=request.to_dict(),
                stop_reason="FIXTURES_MISSING",
            )
        terms = tokenize_query(request.query)
        subject = request_subject(request)
        if not terms and not subject["present"]:
            if errors:
                return self.degraded(
                    "夹具不可读且查询无可匹配词: " + "; ".join(errors),
                    per_source=self._per_source_map(request.sources, ObsStatus.DEGRADED,
                                                    error="unreadable fixtures"),
                    request=request.to_dict(),
                    stop_reason="FIXTURES_INVALID",
                )
            return make_result(
                self.name, ObsStatus.EMPTY,
                per_source=self._per_source_map(request.sources, ObsStatus.EMPTY),
                request=request.to_dict(), error="查询没有可匹配词",
            )
        requested = tuple(request.sources or ())
        # 卡片—来源一致性：请求指定来源时，只在该来源自己的夹具里检索；
        # 只有 request.sources 为空时才回退到“该实体可命中的全部夹具”。
        if requested:
            requested_set = set(requested)
            candidates = [event for event in events
                          if fixture_source_id(event) in requested_set]
        else:
            candidates = list(events)
        scored: list[tuple[float, str, dict]] = []
        for event in candidates:
            score, matched = _score_event(event, terms, subject)
            if matched:
                scored.append((score, str(event.get("event_id") or ""), event))
        scored.sort(key=lambda row: (-row[0], row[1]))
        limit = max(1, int(request.max_results or 10))
        selected = scored[:limit]
        run_id = str(getattr(ctx, "run_id", "") or "")
        now = str(getattr(ctx, "now", "") or "")
        items: list[ObservationItem] = []
        documents: list[ToolDocument] = []
        for rank, (score, _event_id, event) in enumerate(selected, start=1):
            document = fixture_document(event, run_id=run_id, now=now)
            item = fixture_item(event, rank=rank, run_id=run_id)
            # Lead 约定：raw 必带 document_id 与 claims
            item.raw["document_id"] = document.document_id
            item.raw.setdefault("claims", [])
            item.raw["match_score"] = float(score)
            items.append(item)
            documents.append(ToolDocument(document=document, text=str(event.get("text") or "")))
        counts: dict[str, int] = {}
        for item in items:
            counts[item.source_id] = counts.get(item.source_id, 0) + 1
        requested = tuple(request.sources or ())
        if requested:
            # 逐源计数与 items 一致：被请求但没有夹具/命中的来源记 empty(0)
            per_source = {
                source_id: source_status(
                    source_id,
                    ObsStatus.OK if counts.get(source_id, 0) else ObsStatus.EMPTY,
                    count=counts.get(source_id, 0),
                )
                for source_id in requested
            }
        elif items:
            # 未指定来源的实体级回放：命中条目按其真实来源计入 per_source
            per_source = {
                source_id: source_status(source_id, ObsStatus.OK, count=count)
                for source_id, count in sorted(counts.items())
            }
        else:
            per_source = {"fixtures": source_status("fixtures", ObsStatus.EMPTY)}
        error = "; ".join(errors) if errors else None
        if items:
            return make_result(
                self.name, ObsStatus.OK, items=items, per_source=per_source,
                documents=documents, request=request.to_dict(), error=error,
                request_count=1,
            )
        if errors:
            return self.degraded(
                "夹具不可读: " + "; ".join(errors),
                per_source=self._per_source_map(request.sources, ObsStatus.DEGRADED,
                                                error="unreadable fixtures"),
                request=request.to_dict(),
                stop_reason="FIXTURES_INVALID",
            )
        return make_result(
            self.name, ObsStatus.EMPTY, per_source=per_source,
            request=request.to_dict(), request_count=1,
        )

    @staticmethod
    def _per_source_map(sources, status, *, error: str | None = None) -> dict[str, SourceStatus]:
        source_ids = tuple(sources or ()) or ("fixtures",)
        return {sid: source_status(sid, status, error=error,
                                  limited=status is ObsStatus.BLOCKED) for sid in source_ids}

    # -- read ------------------------------------------------------------- #
    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        root = self.root
        events, errors = self._scan()
        target = request.fixture_id or request.document_ref
        if not root.is_dir():
            return self.degraded(
                f"公共记录夹具不可用: {root}",
                per_source={request.source_id or "fixtures": source_status(
                    request.source_id or "fixtures", ObsStatus.DEGRADED,
                    error="fixtures root missing")},
                request=request.to_dict(), stop_reason="FIXTURES_MISSING",
            )
        matched: dict | None = None
        run_id = str(getattr(ctx, "run_id", "") or "")
        if target:
            matched = self._find_event(events, target, run_id)
        elif request.url:
            url_key = util.url_key(request.url)
            for event in events:
                meta_url = str((event.get("meta") or {}).get("url") or "")
                if meta_url and util.url_key(meta_url) == url_key:
                    matched = event
                    break
        if matched is None:
            if errors:
                return self.degraded(
                    "夹具不可读: " + "; ".join(errors),
                    per_source={request.source_id or "fixtures": source_status(
                        request.source_id or "fixtures", ObsStatus.DEGRADED,
                        error="unreadable fixtures")},
                    request=request.to_dict(), stop_reason="FIXTURES_INVALID",
                )
            if request.url and not target:
                return blocked_result(
                    self.name,
                    "offline_only 模式无该 URL 的夹具；不访问网络",
                    stop_reason="OFFLINE_ONLY", request=request.to_dict(),
                    per_source={request.source_id or "fixtures": source_status(
                        request.source_id or "fixtures", ObsStatus.BLOCKED, limited=True)},
                )
            return make_result(
                self.name, ObsStatus.EMPTY,
                per_source={request.source_id or "fixtures": source_status(
                    request.source_id or "fixtures", ObsStatus.EMPTY)},
                request=request.to_dict(), error=f"夹具中无事件: {target or request.url}",
            )
        run_id = str(getattr(ctx, "run_id", "") or "")
        now = str(getattr(ctx, "now", "") or "")
        document = fixture_document(matched, run_id=run_id, now=now)
        text = str(matched.get("text") or "")
        if request.max_chars and len(text) > request.max_chars:
            text = text[: request.max_chars]
        source_id = document.source_id or (request.source_id or "fixtures")
        return make_result(
            self.name, ObsStatus.OK,
            per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)},
            documents=[ToolDocument(document=document, text=text)],
            request=request.to_dict(), request_count=1,
        )

    @staticmethod
    def _find_event(events: list[dict], target: str, run_id: str = "") -> dict | None:
        wanted = str(target)
        for event in events:
            if str(event.get("event_id") or "") == wanted:
                return event
            if event.get("dir") is not None and Path(event["dir"]).name == wanted:
                return event
        # document_ref 也可能是内容寻址的文档 ID（需要 run_id 才能反推指纹）
        for event in events:
            if wanted == util.make_id("D", run_id, fixture_fingerprint(event)):
                return event
        return None


__all__ = ["OfflineConnector", "tokenize_query"]

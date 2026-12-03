"""OpenAlex REST 适配器（``GET https://api.openalex.org/works``）。

契约见 ``docs/CONTRACTS.md`` §4.2：

* 请求 ``search`` / ``per_page`` / ``filter=from_publication_date:...``（可加 ``mailto``）。
* 解析 DOI、标题、``abstract_inverted_index`` 重建摘要、作者、机构、``publication_date``、``type``。
* 状态映射：有记录 ok；明确 0 条 empty；HTTP 429/5xx/超时 degraded；403（及验证码）blocked；
  响应结构异常 degraded——绝不把失败折叠成 empty。
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Mapping
from urllib.parse import parse_qs, urlencode, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..academic_identity import author_metadata_lines, author_name_keys
from .base import (
    BaseConnector,
    ConnectorContext,
    ReadRequest,
    SearchRequest,
    ToolDocument,
    ToolResult,
    build_document,
    build_item,
    classify_http_status,
    declared_access_level,
    html_headers,
    source_family_for,
    source_status,
    urllib_transport,
    HttpRequest,
)

BASE_URL = "https://api.openalex.org/works"
DEFAULT_PER_PAGE_LIMIT = 100
_WORK_ID = r"(W\d{6,})"


class OpenAlexConnector(BaseConnector):
    """OpenAlex ``/works`` 检索与单作品读取。"""

    name = "search_papers"
    connector_type = "openalex"

    def __init__(self, source_ids=("S03",), *, transport=None, timeout: float = 20.0,
                 base_url: str = BASE_URL, mailto: str | None = None,
                 api_key: str | None = None) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = float(timeout)
        self.base_url = base_url.rstrip("/")
        self.mailto = mailto if mailto is not None else os.environ.get("MCA_OPENALEX_EMAIL", "")
        self.api_key = api_key if api_key is not None else (
            os.environ.get("MCA_OPENALEX_API_KEY") or os.environ.get("OPENALEX_API_KEY", ""))

    # -- capability ------------------------------------------------------- #
    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "base_url": self.base_url,
            "supports": {
                "entities": ["work", "author", "institution"],
                "filters": ["from_publication_date", "publication_year", "type"],
                "pagination": "page",
                "fields": ["doi", "title", "abstract", "authorships", "publication_date", "type"],
                "per_source_limit": DEFAULT_PER_PAGE_LIMIT,
            },
            "access_level": AccessLevel.ABSTRACT.value,
            "automated": True,
            "has_mailto": bool(self.mailto),
            "authenticated": bool(self.api_key and self.base_url == BASE_URL),
        }

    # -- search ----------------------------------------------------------- #
    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        sources = tuple(request.sources or self.source_ids)
        primary = self._primary_source(sources)
        started = time.perf_counter()
        author = str(request.filters.get("author_name") or "").strip()
        institution = str(request.filters.get("institution") or request.entity.get("primary_unit") or "").strip()
        institution_id = ""
        institution_names = ()
        request_count = 1
        payload = request.to_dict()
        try:
            if author and institution:
                resolved = self._get(self._institution_url(institution))
                if classify_http_status(resolved.status) is not ObsStatus.OK:
                    return self._failure(request, sources, classify_http_status(resolved.status),
                                         self._status_detail(resolved.status), started)
                institutions = resolved.json()
                institution_id = self._institution_id(institutions, institution)
                if not institution_id:
                    return self._search_unconfirmed(request, sources,
                        "OpenAlex 未能唯一解析机构名或别名", "OPENALEX_INSTITUTION_UNRESOLVED")
                if ctx.reserve_request is not None and not ctx.reserve_request():
                    return self._search_unconfirmed(request, sources,
                        "已查机构 ID，论文检索请求预算已耗尽", "P_BUDGET_EXHAUSTED")
                request_count = 2
                institution_names = next((self._institution_names(record) for record in self._works_of(institutions)
                                          if record.get("id") == f"https://openalex.org/{institution_id}"), ())
            url = self._search_url(request, ctx, primary, author=author,
                                   institution=institution, institution_id=institution_id,
                                   institution_names=institution_names)
            response = self._get(url)
            if (institution_id and request.card_id == "Q02" and not request.entity.get("material_direction")
                    and not request.filters.get("academic_material_topic") and "search" in parse_qs(urlsplit(url).query) and response.status == 200
                    and not any(self._matched_authorship(work, author, institution_id)
                                for work in self._works_of(response.json()))
                    and (ctx.reserve_request is None or ctx.reserve_request())):
                request_count += 1
                url = self._search_url(request, ctx, primary, author=author, institution=institution,
                                       institution_id=institution_id, institution_names=institution_names,
                                       include_topic=False)
                payload["discovery_routes"] = {primary: {"provider": "openalex_author_institution",
                                                          "reason": "主题检索未核实署名，复查同一作者与机构"}}
                response = self._get(url)
        except Exception as exc:
            return self._failure(request, sources, "degraded", f"OpenAlex 请求失败: {exc}",
                                 started, request_count=request_count)
        latency = int((time.perf_counter() - started) * 1000)
        mapped = classify_http_status(response.status)
        if mapped is not ObsStatus.OK:
            error = self._status_detail(response.status)
            return self._failure(request, sources, mapped, error, started,
                                 latency=latency, request_count=request_count)
        try:
            works = self._works_of(response.json())
        except Exception as exc:
            return self._failure(request, sources, "degraded",
                                 f"OpenAlex 响应无法解析: {exc}", started, latency=latency,
                                 request_count=request_count)
        documents: list[ToolDocument] = []
        items = []
        for rank, work in enumerate(works, start=1):
            if institution_id and not self._matched_authorship(work, author, institution_id):
                continue
            item, _abstract = self._parse_work(work, primary, rank)
            if item is not None:
                if institution_id:
                    item.identifiers["author_affiliation_status"] = "matched"
                    item.identifiers["matched_author_name"] = author
                    item.identifiers["matched_institution"] = institution
                    item.identifiers["matched_institution_names"] = list(util.distinct_ordered(institution_names))
                items.append(item)
        if not items:
            per_source = {
                sid: source_status(sid, ObsStatus.EMPTY, count=0) for sid in sources
            }
            result = self.empty(per_source=per_source, request=payload)
            result.request_count = request_count
            return result
        per_source = {
            sid: source_status(sid, ObsStatus.OK, count=len(items), latency_ms=latency)
            for sid in sources
        }
        return self.ok(
            items=items, per_source=per_source, documents=documents,
            request=payload, request_count=request_count,
        )

    # -- read ------------------------------------------------------------- #
    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        source_id = request.source_id or self._primary_source(())
        if getattr(ctx, "offline_only", False):
            return self.blocked(
                "offline_only 模式禁止访问网络来源", stop_reason="OFFLINE_ONLY",
                per_source={source_id: source_status(source_id, ObsStatus.BLOCKED,
                                                     limited=True)})
        policy = getattr(ctx, "policy", None)
        if policy is not None and request.url:
            try:
                allowed = bool(policy.domain_allowed(request.url))
            except Exception:
                allowed = True
            if not allowed:
                return self.blocked(
                    f"域白名单不允许读取: {util.domain_of(request.url)}",
                    stop_reason="P_POLICY_DENIED",
                    per_source={source_id: source_status(source_id, ObsStatus.BLOCKED,
                                                         limited=True)})
        target = self._work_id(request.url)
        if not target:
            return self.blocked("OpenAlex 读原件需要作品 ID 或 DOI URL",
                                stop_reason="READ_TARGET_REQUIRED",
                                request=request.to_dict())
        try:
            response = self._get(f"{self.base_url}/{target}")
        except Exception as exc:
            return self.degraded(f"OpenAlex 请求失败: {exc}",
                                 per_source={source_id: source_status(
                                     source_id, ObsStatus.DEGRADED, error=str(exc))},
                                 request=request.to_dict())
        mapped = classify_http_status(response.status)
        if mapped is not ObsStatus.OK:
            error = self._status_detail(response.status)
            if mapped is ObsStatus.BLOCKED:
                return self.blocked(error, request=request.to_dict(),
                                    per_source={source_id: source_status(
                                        source_id, ObsStatus.BLOCKED, limited=True,
                                        error=error)},
                                    stop_reason="ACCESS_DENIED")
            return self.degraded(error, per_source={source_id: source_status(
                source_id, mapped, error=error)}, request=request.to_dict())
        try:
            work = response.json()
            if not isinstance(work, Mapping):
                raise ValueError("response is not a JSON object")
            abstract = _reconstruct_abstract(work.get("abstract_inverted_index"))
        except Exception as exc:
            return self.degraded(f"OpenAlex 响应无法解析: {exc}",
                                 per_source={source_id: source_status(
                                     source_id, ObsStatus.DEGRADED, error=str(exc))},
                                 request=request.to_dict())
        info = _work_info(work)
        access = declared_access_level(ctx, source_id, default=AccessLevel.ABSTRACT)
        notes = "" if abstract else "OpenAlex 仅返回索引元数据，无摘要正文"
        # the stored text must contain the title and date so a quote taken from
        # them can be located by the verifier
        body = "\n".join(
            part for part in (
                f"标题：{info['title']}" if info.get("title") else "",
                f"DOI：{info.get('doi')}" if info.get("doi") else "",
                f"出版日：{info['publish_date']}" if info.get("publish_date") else "",
                f"出版者：{info['publisher']}" if info.get("publisher") else "",
                *author_metadata_lines(info["raw"]["authorships"]),
                f"摘要：{abstract}" if abstract else "",
            ) if part
        )
        document = build_document(
            run_id=str(getattr(ctx, "run_id", "") or ""),
            source_id=source_id,
            url=info["url"] or request.url,
            text=body,
            publisher=info["publisher"],
            title=info["title"],
            doc_type=info["doc_type"],
            source_family=info["source_family"],
            publish_date=info["publish_date"],
            event_date=info["publish_date"],
            fetched_at=str(getattr(ctx, "now", "") or ""),
            access_level=access if abstract else AccessLevel.METADATA,
            locator_kind="paragraph" if abstract else "none",
            language=info["language"],
            identifiers=info["identifiers"],
            raw=info["raw"],
            notes=notes,
        )
        return self.ok(
            per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)},
            documents=[ToolDocument(document=document, text=body)],
            request=request.to_dict(), request_count=1,
        )

    # -- helpers ---------------------------------------------------------- #
    def _get(self, url: str):
        headers = html_headers()
        headers["Accept"] = "application/json"
        if self.api_key and self.base_url == BASE_URL:
            headers["Authorization"] = f"Bearer {self.api_key.strip()}"
        return self.transport(HttpRequest(url=url, headers=headers, timeout=self.timeout,
                                          redirect_allowed=lambda _url: False))

    def _status_detail(self, status: int) -> str:
        if status == 429 and not (self.api_key and self.base_url == BASE_URL):
            return "OpenAlex HTTP 429：匿名访问受限，可配置 MCA_OPENALEX_API_KEY"
        return f"OpenAlex HTTP {status}"

    def _primary_source(self, sources: tuple[str, ...]) -> str:
        for source_id in sources:
            if source_id in self.source_ids:
                return source_id
        return self.source_ids[0] if self.source_ids else (sources[0] if sources else "S03")

    def _search_url(self, request: SearchRequest, ctx: ConnectorContext, primary_source: str,
                    *, author: str, institution: str, institution_id: str,
                    institution_names: tuple[str, ...] = (),
                    include_topic: bool = True) -> str:
        limit = self._per_page(request, ctx, primary_source)
        params: dict[str, str] = {"per_page": str(limit)}
        query = (request.query or "") if include_topic else ""
        if author and query:
            names = [author, institution, *institution_names, request.entity.get("canonical_name"),
                     request.entity.get("primary_unit")]
            for name in sorted({str(value) for value in names if value}, key=len, reverse=True):
                # CJK phrases may adjoin other CJK words, while Latin names should match whole words.
                pattern = re.escape(name)
                if not util.has_cjk(name):
                    pattern = rf"(?<!\w){pattern}(?!\w)"
                query = re.sub(pattern, " ", query, flags=re.IGNORECASE)
            query = " ".join(query.strip(" \t\r\n\"'“”‘’（）()[]【】，,、;；/／").split())
            if institution_id and request.card_id == "Q02" and re.fullmatch(
                    r"(?:(?:作者|学术论文|论文|检索|author|papers?|publications?)[\s,，、/／]*)+",
                    query, re.IGNORECASE):
                query = ""
        if query:
            params["search"] = query
        filters: list[str] = []
        year = (request.year or "").strip()
        if year:
            filters.append(f"from_publication_date:{_year_start(year)}")
        filter_map = {
            "from_publication_date": "from_publication_date",
            "to_publication_date": "to_publication_date",
            "publication_year": "publication_year",
            "type": "type",
        }
        for key, api_key in filter_map.items():
            value = request.filters.get(key) if isinstance(request.filters, Mapping) else None
            if value:
                filters.append(f"{api_key}:{value}")
        if author:
            filters.append(f"raw_author_name.search:{author}")
        if institution_id:
            filters.append(f"institutions.id:{institution_id}")
            if not query or (request.card_id == "Q02" and not request.filters.get("academic_material_topic")):
                params["sort"] = "publication_date:desc"
            if request.card_id == "Q02" and ctx.config is not None:
                batch = ctx.store.get_run(ctx.run_id) if ctx.store is not None and ctx.run_id else None
                cutoff = util.parse_date(getattr(batch, "cutoff_date", None) or ctx.now)
                if cutoff is not None:
                    if not year and not request.filters.get("from_publication_date"):
                        start = util.window_start(cutoff, ctx.config.thresholds.default_window_months)
                        filters.append(f"from_publication_date:{start.isoformat()}")
                    if not request.filters.get("to_publication_date"):
                        filters.append(f"to_publication_date:{cutoff.isoformat()}")
        elif request.filters.get("institution"):
            filters.append(f"raw_affiliation_strings.search:{request.filters['institution']}")
        if filters:
            params["filter"] = ",".join(util.distinct_ordered(filters))
        if self.mailto:
            params["mailto"] = str(self.mailto)
        return f"{self.base_url}?{urlencode(params)}"

    def _institution_url(self, institution: str) -> str:
        params = {"search": institution, "per_page": "15",
                  "select": "id,display_name,display_name_alternatives,international"}
        return f"{self.base_url.rsplit('/', 1)[0]}/institutions?{urlencode(params)}"

    @classmethod
    def _institution_id(cls, payload: Any, institution: str) -> str:
        target = util.norm_for_match(institution)
        exact_ids = set()
        for record in cls._works_of(payload):
            identifier = re.fullmatch(r"https://openalex\.org/(I\d+)", str(record.get("id") or ""))
            if identifier and any(target == util.norm_for_match(name) for name in cls._institution_names(record)):
                exact_ids.add(identifier.group(1))
        return next(iter(exact_ids)) if len(exact_ids) == 1 else ""

    @staticmethod
    def _institution_names(record: Mapping[str, Any]) -> tuple[str, ...]:
        translations = (record.get("international") or {}).get("display_name") or {}
        names = (record.get("display_name"), *(record.get("display_name_alternatives") or ()),
                 *translations.values())
        return tuple(name for name in names if isinstance(name, str) and name)

    @staticmethod
    def _matched_authorship(work: Mapping[str, Any], author: str, institution_id: str) -> bool:
        expected = author_name_keys(author)
        institution_url = f"https://openalex.org/{institution_id}"
        for authorship in work.get("authorships") or ():
            if not isinstance(authorship, Mapping):
                continue
            names = (authorship.get("raw_author_name"), (authorship.get("author") or {}).get("display_name"))
            if not any(expected.intersection(author_name_keys(str(name or ""))) for name in names):
                continue
            if any(isinstance(unit, Mapping) and unit.get("id") == institution_url
                   for unit in (authorship.get("institutions") or ())):
                return True
        return False

    def _search_unconfirmed(self, request, sources, error, reason):
        return ToolResult(tool=self.name, status=ObsStatus.UNKNOWN_EMPTY,
            per_source={sid: source_status(sid, ObsStatus.UNKNOWN_EMPTY, error=error) for sid in sources},
            request=request.to_dict(), error=error, stop_reason=reason, retry_allowed=False)

    def _per_page(self, request: SearchRequest, ctx: ConnectorContext, source_id: str) -> int:
        try:
            wanted = max(1, int(request.max_results or 10))
        except (TypeError, ValueError):
            wanted = 10
        limit = DEFAULT_PER_PAGE_LIMIT
        config = getattr(ctx, "config", None)
        if config is not None:
            try:
                source = config.source(source_id)
                per_source = int((source.supports or {}).get("per_source_limit") or 0)
                if per_source > 0:
                    limit = min(limit, per_source)
            except Exception:
                pass
        return max(1, min(wanted, limit))

    @staticmethod
    def _works_of(payload: Any) -> list[dict]:
        if not isinstance(payload, Mapping):
            raise ValueError("response is not a JSON object")
        results = payload.get("results")
        if not isinstance(results, list):
            raise ValueError("response has no results list")
        return [work for work in results if isinstance(work, Mapping)]

    def _parse_work(self, work: Mapping[str, Any], source_id: str,
                    rank: int) -> tuple[Any, str]:
        info = _work_info(work)
        abstract = _reconstruct_abstract(work.get("abstract_inverted_index"))
        if not info["title"]:
            return None, abstract
        item = build_item(
            title=info["title"],
            url=info["url"],
            publisher=info["publisher"],
            source_id=source_id,
            source_family=info["source_family"],
            publish_date=info["publish_date"],
            event_date=info["publish_date"],
            doc_type=info["doc_type"],
            access_level=AccessLevel.ABSTRACT,
            snippet=util.clip(abstract, 320) if abstract else "",
            rank=rank,
            identifiers={**info["identifiers"], **({"abstract_text": util.redact_pii(abstract)[:3600]} if abstract else {})},
            raw=info["raw"],
        )
        return item, abstract

    def _failure(self, request: SearchRequest, sources: tuple[str, ...], status: Any,
                 error: str, started: float, *, latency: int | None = None,
                 request_count: int = 1) -> ToolResult:
        try:
            mapped = ObsStatus(str(status))
        except ValueError:
            mapped = ObsStatus.DEGRADED
        if latency is None:
            latency = int((time.perf_counter() - started) * 1000)
        per_source = {
            sid: source_status(sid, mapped, error=error,
                               limited=mapped is ObsStatus.BLOCKED, latency_ms=latency)
            for sid in (sources or self.source_ids)
        }
        if mapped is ObsStatus.BLOCKED:
            result = self.blocked(error, per_source=per_source, request=request.to_dict(),
                                  stop_reason="ACCESS_DENIED")
        else:
            result = self.degraded(error, per_source=per_source, request=request.to_dict())
        result.request_count = request_count
        return result

    @staticmethod
    def _work_id(url: str) -> str:
        if not url:
            return ""
        text = str(url).strip()
        doi = _doi_of(text)
        if doi:
            return f"https://doi.org/{doi}"
        import re

        match = re.search(_WORK_ID, text)
        if match:
            return match.group(1)
        return ""


# --------------------------------------------------------------------------- #
# parsing helpers
# --------------------------------------------------------------------------- #
def _year_start(year: str) -> str:
    date = util.parse_date(year)
    if date:
        return date.strftime("%Y-%m-%d")
    digits = "".join(ch for ch in year if ch.isdigit())
    if len(digits) >= 4:
        return f"{digits[:4]}-01-01"
    return year


def _doi_of(value: str) -> str:
    text = str(value or "").strip()
    lowered = text.lower()
    if "doi.org/" in lowered:
        text = text[lowered.index("doi.org/") + len("doi.org/"):]
    elif lowered.startswith("doi:"):
        text = text[4:]
    if text.startswith("10.") and len(text) > 6:
        return text.strip()
    return ""


def _reconstruct_abstract(inverted: Any) -> str:
    """由 ``abstract_inverted_index`` 重建摘要文本（按词位排序）。"""
    if not isinstance(inverted, Mapping):
        return ""
    positions: list[tuple[int, str]] = []
    for word, indexes in inverted.items():
        if not isinstance(indexes, (list, tuple)):
            continue
        for index in indexes:
            try:
                positions.append((int(index), str(word)))
            except (TypeError, ValueError):
                continue
    if not positions:
        return ""
    positions.sort(key=lambda pair: pair[0])
    return util.norm_text(" ".join(word for _index, word in positions))


def _work_info(work: Mapping[str, Any]) -> dict:
    """把 OpenAlex work 规范化成条目/文档字段。"""
    doi = _doi_of(str(work.get("doi") or ""))
    openalex_id = str(work.get("id") or "")
    title = str(work.get("display_name") or work.get("title") or "")
    publication_date = work.get("publication_date")
    if not publication_date and work.get("publication_year"):
        publication_date = f"{work.get('publication_year')}-01-01"
    location = work.get("primary_location") or {}
    source = (location.get("source") or {}) if isinstance(location, Mapping) else {}
    publisher = str(source.get("display_name") or source.get("host_organization_name") or "")
    landing = ""
    if isinstance(location, Mapping):
        landing = str(location.get("landing_page_url") or "")
    url = f"https://doi.org/{doi}" if doi else (landing or openalex_id)
    work_type = str(work.get("type") or "")
    doc_type = DocType.OTHER if work_type in {"dataset", "software", "erratum"} else DocType.PAPER
    authorships: list[dict] = []
    institutions: list[str] = []
    for authorship in work.get("authorships") or []:
        if not isinstance(authorship, Mapping):
            continue
        author = authorship.get("author") or {}
        name = str(author.get("display_name") or authorship.get("raw_author_name") or "")
        units = [str(institution["display_name"]) for institution in authorship.get("institutions") or ()
                 if isinstance(institution, Mapping) and institution.get("display_name")]
        institutions.extend(units)
        if name:
            authorships.append({"name": name, "institutions": util.distinct_ordered(units)})
    language = str(work.get("language") or "en")
    return {
        "title": title,
        "url": url,
        "publisher": publisher,
        "publish_date": util.iso_date(publication_date),
        "doc_type": doc_type,
        "source_family": source_family_for(doi=doi, url=url, title=title),
        "language": language,
        "identifiers": {
            "doi": doi,
            "openalex_id": openalex_id,
            "type": work_type,
            "publication_year": work.get("publication_year"),
            "cited_by_count": work.get("cited_by_count"),
            "is_oa": (work.get("open_access") or {}).get("is_oa") is True,
        },
        "raw": {
            "openalex_id": openalex_id,
            "type": work_type,
            "authors": [row["name"] for row in authorships],
            "authorships": authorships[:50],
            "institutions": util.distinct_ordered(institutions),
            "language": language,
            "cited_by_count": work.get("cited_by_count"),
            "referenced_works": list(work.get("referenced_works") or ())[:50],
            "is_retracted": work.get("is_retracted"),
        },
    }


__all__ = ["BASE_URL", "DEFAULT_PER_PAGE_LIMIT", "OpenAlexConnector"]

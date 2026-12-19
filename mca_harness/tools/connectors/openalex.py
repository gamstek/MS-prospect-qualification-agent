"""OpenAlex REST 适配器（``GET https://api.openalex.org/works``）。

契约见 ``docs/CONTRACTS.md`` §4.2：

* 请求 ``search`` / ``per_page`` / ``filter=from_publication_date:...``（可加 ``mailto``）。
* 解析 DOI、标题、``abstract_inverted_index`` 重建摘要、作者、机构、``publication_date``、``type``。
* 状态映射：有记录 ok；明确 0 条 empty；HTTP 429/5xx/超时 degraded；403（及验证码）blocked；
  响应结构异常 degraded——绝不把失败折叠成 empty。
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from threading import Lock
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlencode, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ...academic_papers import INDEX_FUNDING_RECORDS, index_funding_line, index_funding_records
from ..academic_identity import (
    author_metadata_lines,
    author_name_keys,
    discovery_pinyin_variants,
    latin_name_variants,
)
from ..academic_institution import verified_institution_domains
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
    normalize_doi as _doi_of,
    source_family_for,
    source_status,
    urllib_transport,
    year_start as _year_start,
    HttpRequest,
    HttpResponse,
)

BASE_URL = "https://api.openalex.org/works"
_logger = logging.getLogger(__name__)
DEFAULT_PER_PAGE_LIMIT = 100
_WORK_ID = r"(W\d{6,})"
_AUTHOR_ID = r"https://openalex\.org/(A\d+)"
_INSTITUTION_ID = re.compile(r"https://openalex\.org/(I\d+)")
_UNRESOLVED_INSTITUTION = "OPENALEX_INSTITUTION_UNRESOLVED"
_INSTITUTION_FIELDS = "id,display_name,display_name_alternatives,international,homepage_url,ror"


@dataclass(frozen=True)
class _InstitutionMatch:
    identifier: str
    names: tuple[str, ...]
    ror: str = ""
    proof_domain: str = ""
    proof_document_id: str = ""
    homepage_host: str = ""


@dataclass(frozen=True)
class _InstitutionResolution:
    match: _InstitutionMatch | None = None
    author_id: str = ""
    reason: str = _UNRESOLVED_INSTITUTION
    status: ObsStatus = ObsStatus.UNKNOWN_EMPTY
    issue: str = "OpenAlex 未能唯一解析机构名或别名"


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
        self._institution_lock = Lock()
        self._exact_institutions: dict[tuple[str, str], tuple[_InstitutionMatch | None, str]] = {}
        self._domain_institutions: dict[tuple[str, str, str], _InstitutionMatch] = {}
        self._failed_institution_proofs: set[
            tuple[str, str, str, tuple[str, ...], tuple[str, ...]]
        ] = set()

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
        institution = str(
            request.filters.get("institution") or request.entity.get("primary_unit") or ""
        ).strip()
        topic = str(request.filters.get("academic_need_topic") or "").strip()
        institution_id = ""
        institution_names = ()
        author_id = ""
        include_topic = True
        request_count = 0
        payload = request.to_dict()

        def fetch(url: str) -> HttpResponse | None:
            nonlocal request_count
            # The registry charges the initial source request. Only additional calls reserve here.
            if request_count and ctx.reserve_request is not None and not ctx.reserve_request():
                return None
            request_count += 1
            return self._get(url)

        routing = payload.setdefault("discovery_routes", {}).setdefault(primary, {})
        try:
            if author and institution:
                resolution = self._resolve_institution(
                    request, ctx, author, institution, fetch, routing)
                if (match := resolution.match) is None:
                    return self._institution_result(payload, sources, resolution.status,
                        resolution.issue, resolution.reason, request_count)
                author_id = resolution.author_id
                institution_id = match.identifier
                institution_names = tuple(util.distinct_ordered((institution, *match.names)))
            url = self._search_url(
                request, ctx, primary, author=author, institution=institution,
                institution_id=institution_id, institution_names=institution_names,
                author_id=author_id,
            )
            response = fetch(url)
            if response is None:
                return self._institution_result(payload, sources, ObsStatus.UNKNOWN_EMPTY,
                    "已查机构 ID，论文检索请求预算已耗尽", "P_BUDGET_EXHAUSTED", request_count)
            if (institution_id and request.card_id == "Q02"
                    and not request.entity.get("material_direction")
                    and not request.filters.get("academic_material_topic")
                    and "search" in parse_qs(urlsplit(url).query) and response.status == 200
                    and not any(self._matched_authorship(work, author, institution_id, author_id)
                                for work in self._works_of(response.json()))):
                alternate = self._search_url(request, ctx, primary, author=author,
                    institution=institution, institution_id=institution_id,
                    institution_names=institution_names, include_topic=False, author_id=author_id)
                if (retried := fetch(alternate)) is not None:
                    include_topic = False
                    routing.update(provider="openalex_author_institution",
                                   reason="主题检索未核实署名，复查同一作者与机构")
                    response = retried
            matched_initial = [
                work for work in self._works_of(response.json())
                if response.status == 200 and self._matched_authorship(
                    work, author, institution_id, author_id,
                )
            ] if institution_id else []
            oa_initial = sum(
                1 for work in matched_initial
                if isinstance(work, Mapping)
                and ((work.get("open_access") or {}).get("is_oa") is True)
                and bool(work.get("abstract_inverted_index"))
            )
            if (institution_id and not author_id and request.card_id == "Q02"
                    and response.status == 200
                    and (len(matched_initial) < 5 or oa_initial < 3)):
                # Generalize author discovery across romanized spelling variants
                # (e.g., joined vs hyphenated given name) and OpenAlex author profiles
                # so one spelling variant does not hide the researcher's main OA works.
                search_candidates = list(util.distinct_ordered((
                    author,
                    *discovery_pinyin_variants(str(request.entity.get("canonical_name") or "")),
                    *latin_name_variants(author),
                )))
                profile_records: list[dict[str, Any]] = []
                for candidate_name in search_candidates[:3]:
                    if not candidate_name or util.has_cjk(candidate_name):
                        continue
                    profiles = fetch(self._author_url(candidate_name, include_affiliations=True))
                    if profiles is None:
                        break
                    if profiles.status == 200:
                        profile_records.extend(self._works_of(profiles.json()))
                if profile_records:
                    candidate, discovered_variants = self._top_author_profile_with_variants(
                        {"results": profile_records}, search_candidates, institution_id,
                    )
                    if discovered_variants:
                        routing["discovered_author_variants"] = list(discovered_variants)
                    if candidate:
                        routing.update(
                            provider="openalex_author_id",
                            reason="按作者索引与多拼写变体归并同机构论文",
                        )
                        alternate = self._search_url(
                            request, ctx, primary, author=author,
                            institution=institution, institution_id=institution_id,
                            institution_names=institution_names, include_topic=include_topic,
                            author_id=candidate,
                        )
                        if (retried := fetch(alternate)) is not None and retried.status == 200:
                            retried_matched = [
                                w for w in self._works_of(retried.json())
                                if self._matched_authorship(w, author, institution_id, candidate)
                            ]
                            retried_oa = sum(
                                1 for w in retried_matched
                                if isinstance(w, Mapping)
                                and ((w.get("open_access") or {}).get("is_oa") is True)
                                and bool(w.get("abstract_inverted_index"))
                            )
                            if (len(retried_matched) >= len(matched_initial)
                                    or retried_oa > oa_initial):
                                author_id = candidate
                                response = retried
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
        if author and not author_id:
            direction = str(request.entity.get("material_direction") or topic)
            author_id = self._top_author_from_works(works, author, institution_id, direction)
        if author_id:
            routing["selected_author_id"] = author_id
        if not routing:
            payload.pop("discovery_routes", None)
        documents: list[ToolDocument] = []
        items = []
        for rank, work in enumerate(works, start=1):
            if (institution_id or author_id) and not self._matched_authorship(
                work, author, institution_id, author_id,
            ):
                if request.card_id == "Q02" and institution_id and author:
                    from ...runtime.academic_relations import retain_relationship_candidate

                    candidate, _ = self._parse_work(work, primary, rank)
                    if candidate is not None:
                        retain_relationship_candidate(routing, candidate, author)
                continue
            item, abstract = self._parse_work(work, primary, rank)
            if item is not None:
                if institution_id:
                    item.identifiers["author_affiliation_status"] = "matched"
                    item.identifiers["matched_author_name"] = author
                    item.identifiers["matched_institution"] = institution
                    item.identifiers["matched_institution_names"] = list(util.distinct_ordered(institution_names))
                items.append(item)
                if topic and abstract and item.url and item.doc_type == DocType.PAPER and len(documents) < 3:
                    citation_text = f"标题：{item.title}\n摘要：{util.redact_pii(abstract)[:3600]}"
                    document = build_document(
                        run_id=str(ctx.run_id or ""), source_id=primary, url=item.url,
                        text=citation_text, title=item.title, publisher=item.publisher,
                        source_family=item.source_family, doc_type=DocType.PAPER,
                        publish_date=item.publish_date, fetched_at=str(ctx.now or ""),
                        access_level=AccessLevel.ABSTRACT, locator_kind="paragraph",
                        identifiers={**item.identifiers, "academic_need_topic": topic},
                        notes="主题检索所得文献摘要，用于需求预研。")
                    documents.append(ToolDocument(document=document, text=citation_text))
        if request.card_id == "Q02" and institution_id and len(items) > 1:
            from ...academic_papers import paper_task_priority

            oa_friendly_prefixes = (
                "10.1038/",
                "10.48550/arxiv.",
                "10.1007/",
                "10.3390/",
                "10.1371/",
                "10.1039/",
                "10.1088/",
            )

            def _oa_readability_rank(item: ObservationItem) -> int:
                doi = str((item.identifiers or {}).get("doi") or "").lower()
                is_oa = bool((item.raw or {}).get("is_oa"))
                friendly = any(doi.startswith(prefix) for prefix in oa_friendly_prefixes)
                if is_oa and friendly:
                    return 0
                if friendly:
                    return 1
                if is_oa:
                    return 2
                return 3

            items.sort(
                key=lambda item: (
                    _oa_readability_rank(item),
                    -paper_task_priority(item),
                    0 if item.snippet else 1,
                    item.rank or 999,
                )
            )
            for new_rank, item in enumerate(items, start=1):
                item.rank = new_rank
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
        awards = work.get("awards") or ()
        funding = index_funding_records(
            (award.get("funder_display_name"), award.get("funder_award_id"))
            for award in awards if isinstance(award, Mapping)
        ) if isinstance(awards, (tuple, list)) else []
        if funding:
            info["identifiers"][INDEX_FUNDING_RECORDS] = funding
        # the stored text must contain the title and date so a quote taken from
        # them can be located by the verifier
        body = "\n".join(
            part for part in (
                f"标题：{info['title']}" if info.get("title") else "",
                f"DOI：{info.get('doi')}" if info.get("doi") else "",
                f"出版日：{info['publish_date']}" if info.get("publish_date") else "",
                f"出版者：{info['publisher']}" if info.get("publisher") else "",
                *author_metadata_lines(info["raw"]["authorships"]),
                *(index_funding_line(record) for record in funding),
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
            locator_kind="paragraph" if abstract or funding else "none",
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
                    include_topic: bool = True, author_id: str = "") -> str:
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
        if author_id:
            filters.append(f"author.id:{author_id}")
        elif author:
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
        params = {"search": institution, "per_page": "15", "select": _INSTITUTION_FIELDS}
        return f"{self.base_url.rsplit('/', 1)[0]}/institutions?{urlencode(params)}"

    def _author_url(self, author: str, *, include_affiliations: bool = False) -> str:
        fields = "id,display_name,display_name_alternatives,works_count,last_known_institutions"
        if include_affiliations:
            fields += ",affiliations"
        params = {"search": author, "per_page": "10",
                  "select": fields}
        return f"{self.base_url.rsplit('/', 1)[0]}/authors?{urlencode(params)}"

    def _resolve_institution(
        self, request: SearchRequest, ctx: ConnectorContext, author: str, institution: str,
        fetch: Callable[[str], HttpResponse | None], routing: dict[str, Any],
    ) -> _InstitutionResolution:
        unit = util.norm_for_match(institution).casefold()
        opportunity_id = str(request.opportunity.get("opportunity_id") or "")
        scope = (ctx.run_id, opportunity_id, unit)
        key = (ctx.run_id, unit)
        with self._institution_lock:
            if match := self._domain_institutions.get(scope):
                self._log_resolved_institution(routing, match)
                return _InstitutionResolution(match)
            cached = self._exact_institutions.get(key) if ctx.run_id else None
            if cached is None:
                response = fetch(self._institution_url(institution))
                if (failure := self._institution_http_failure(response, routing, "name_lookup")):
                    return failure
                rows = self._works_of(response.json())
                exact: dict[str, Mapping] = {}
                for record in rows:
                    if ((identifier := _INSTITUTION_ID.fullmatch(str(record.get("id") or "")))
                            and unit in {util.norm_for_match(name).casefold()
                                         for name in self._institution_names(record)}):
                        exact[identifier[1]] = record
                if len(exact) == 1:
                    identifier, record = next(iter(exact.items()))
                    match = _InstitutionMatch(identifier, self._institution_names(record),
                                              str(record.get("ror") or ""),
                                              homepage_host=util.domain_of(str(
                                                  record.get("homepage_url") or "")))
                    cached = (match, "exact_name")
                else:
                    reason = "ambiguous_name" if exact else "name_not_found"
                    cached = (None, reason)
                if ctx.run_id:
                    self._exact_institutions[key] = cached
            match, basis = cached
            if match is not None:
                self._log_resolved_institution(routing, match)
                return _InstitutionResolution(match)

            routing["institution_resolution"] = {"state": "unresolved", "reason": basis}
            # Only the author card uses the fallback; other cards can reuse its confirmed match.
            input_unit = util.norm_for_match(request.entity.get("primary_unit") or "").casefold()
            if request.card_id != "Q02" or unit != input_unit:
                return _InstitutionResolution()
            batch = ctx.store.get_run(ctx.run_id) if ctx.store is not None and ctx.run_id else None
            proofs = verified_institution_domains(
                ctx.store, ctx.run_id, opportunity_id, institution, ctx.policy,
                cutoff=getattr(batch, "cutoff_date", None) or ctx.now,
            )
            if not proofs:
                return _InstitutionResolution()
            return self._resolve_institution_by_domain(scope, proofs, author, fetch, routing)

    def _resolve_institution_by_domain(
        self, scope: tuple[str, str, str], proofs: Mapping[str, str], author: str,
        fetch: Callable[[str], HttpResponse | None], routing: dict[str, Any],
    ) -> _InstitutionResolution:
        lookup = (*scope, tuple(sorted(author_name_keys(author))), tuple(sorted(proofs)))
        detail = routing["institution_resolution"]
        detail["attempted_domains"] = sorted(proofs)
        if lookup in self._failed_institution_proofs:
            detail["reason"] = "already_checked_domains"
            return _InstitutionResolution()
        response = fetch(self._author_url(author, include_affiliations=True))
        if (failure := self._institution_http_failure(response, routing, "author_profiles")):
            return failure
        profiles = response.json()
        institutions = self._institutions_from_authors(profiles, author)
        matches = {}
        if institutions:
            params = {"filter": f"openalex:{'|'.join(institutions)}", "per_page": "25",
                      "select": _INSTITUTION_FIELDS}
            url = f"{self.base_url.rsplit('/', 1)[0]}/institutions?{urlencode(params)}"
            records = fetch(url)
            if (failure := self._institution_http_failure(records, routing, "official_domains")):
                return failure
            for record in self._works_of(records.json()):
                identifier = _INSTITUTION_ID.fullmatch(str(record.get("id") or ""))
                host = util.domain_of(str(record.get("homepage_url") or "")).removeprefix("www.")
                if identifier and identifier[1] in institutions and host in proofs:
                    matches[identifier[1]] = _InstitutionMatch(
                        identifier[1], self._institution_names(record),
                        str(record.get("ror") or ""), host, proofs[host],
                    )
        if len(matches) != 1:
            detail["reason"] = (
                "ambiguous_official_domain" if matches else "official_domain_not_found"
            )
            self._failed_institution_proofs.add(lookup)
            return _InstitutionResolution()
        match = next(iter(matches.values()))
        self._domain_institutions[scope] = match
        self._log_resolved_institution(routing, match)
        author_id = self._top_author_profile(
            profiles, author, match.identifier, eligible_ids=institutions[match.identifier],
        )
        return _InstitutionResolution(match, author_id)

    @staticmethod
    def _log_resolved_institution(routing: dict[str, Any], match: _InstitutionMatch) -> None:
        detail = {
            "state": "resolved",
            "openalex_id": match.identifier,
            "institution_names": list(match.names[:16]),
        }
        if match.ror:
            detail["ror"] = match.ror
        if match.proof_domain:
            detail.update(proof_domain=match.proof_domain, document_id=match.proof_document_id)
        if match.homepage_host:
            detail["homepage_host"] = match.homepage_host
        routing["institution_resolution"] = detail

    def _institution_http_failure(
        self, response: HttpResponse | None, routing: dict[str, Any], stage: str,
    ) -> _InstitutionResolution | None:
        if response is not None and classify_http_status(response.status) is ObsStatus.OK:
            return None
        routing.setdefault("institution_resolution", {}).update(state="failed", stage=stage)
        if response is None:
            return _InstitutionResolution(reason="P_BUDGET_EXHAUSTED", issue="机构查证请求预算已耗尽")
        mapped = classify_http_status(response.status)
        status = ObsStatus.BLOCKED if mapped is ObsStatus.BLOCKED else ObsStatus.DEGRADED
        return _InstitutionResolution(
            reason="OPENALEX_INSTITUTION_LOOKUP_FAILED", status=status,
            issue=f"OpenAlex 机构查证 · {self._status_detail(response.status)}",
        )

    @classmethod
    def _institutions_from_authors(cls, payload: Any, author: str) -> dict[str, tuple[str, ...]]:
        expected = author_name_keys(author)
        profiles = []
        for profile in cls._works_of(payload)[:10]:
            identifier = re.fullmatch(_AUTHOR_ID, str(profile.get("id") or ""))
            names = (profile.get("display_name"), *(profile.get("display_name_alternatives") or ()))
            if identifier and any(expected & author_name_keys(str(name or "")) for name in names):
                profiles.append((identifier[1], profile))
        # Keep recent affiliations ahead of the longer historical list for the one batch request.
        matches: dict[str, list[str]] = {}
        for historical in (False, True):
            for author_id, profile in profiles:
                units = ([row.get("institution") for row in (profile.get("affiliations") or ())
                          if isinstance(row, Mapping)] if historical
                         else profile.get("last_known_institutions") or ())
                for unit in units:
                    if (isinstance(unit, Mapping)
                            and (match := _INSTITUTION_ID.fullmatch(str(unit.get("id") or "")))
                            and (len(matches) < 25 or match[1] in matches)):
                        matches.setdefault(match[1], []).append(author_id)
        return {key: tuple(util.distinct_ordered(ids)) for key, ids in matches.items()}

    @classmethod
    def _top_author_profile_with_variants(
        cls,
        payload: Any,
        author_candidates: Sequence[str],
        institution_id: str,
        *,
        eligible_ids: tuple[str, ...] = (),
    ) -> tuple[str, tuple[str, ...]]:
        """Select the best matching same-institution OpenAlex author profile and collect
        all romanized spelling variants observed on that profile.
        """
        expected: set[str] = set()
        literals: set[str] = set()
        for candidate in author_candidates:
            if not candidate:
                continue
            expected.update(author_name_keys(candidate))
            literals.add(util.norm_for_match(candidate).casefold())
        institution_url = f"https://openalex.org/{institution_id}"
        ranks: dict[str, tuple[bool, bool, bool, int, int]] = {}
        variants_by_id: dict[str, list[str]] = {}
        for position, record in enumerate(cls._works_of(payload)):
            identifier = re.fullmatch(_AUTHOR_ID, str(record.get("id") or ""))
            if not identifier or (eligible_ids and identifier[1] not in eligible_ids):
                continue
            names = [
                str(name).strip()
                for name in (record.get("display_name"), *(record.get("display_name_alternatives") or ()))
                if isinstance(name, str) and str(name).strip()
            ]
            if not any(expected & author_name_keys(name) for name in names):
                continue
            units = record.get("last_known_institutions") or ()
            history = (row.get("institution") for row in record.get("affiliations") or ()
                       if isinstance(row, Mapping))
            works_count = int(record.get("works_count") or 0)
            rank = (
                any(isinstance(unit, Mapping) and unit.get("id") == institution_url for unit in units),
                any(isinstance(unit, Mapping) and unit.get("id") == institution_url for unit in history),
                any(util.norm_for_match(name).casefold() in literals for name in names),
                works_count,
                -position,
            )
            key = identifier[1]
            if key not in ranks or rank > ranks[key]:
                ranks[key] = rank
            matched_names = [
                name for name in names
                if not util.has_cjk(name) and (expected & author_name_keys(name))
            ]
            variants_by_id.setdefault(key, []).extend(matched_names)
        best = max(ranks, key=ranks.__getitem__, default="")
        if not best:
            return "", ()
        return best, tuple(util.distinct_ordered(variants_by_id.get(best, ())))

    @classmethod
    def _top_author_profile(
        cls, payload: Any, author: str, institution_id: str, *, eligible_ids: tuple[str, ...] = (),
    ) -> str:
        """Prefer the input unit and literal name, using provider rank to break ties."""
        best, _ = cls._top_author_profile_with_variants(
            payload, (author,), institution_id, eligible_ids=eligible_ids,
        )
        return best

    @staticmethod
    def _institution_names(record: Mapping[str, Any]) -> tuple[str, ...]:
        translations = (record.get("international") or {}).get("display_name") or {}
        names = (record.get("display_name"), *(record.get("display_name_alternatives") or ()),
                 *translations.values())
        return tuple(name for name in names if isinstance(name, str) and name)

    @staticmethod
    def _matching_work_authors(
        work: Mapping[str, Any], author: str, institution_id: str,
    ) -> dict[str, bool]:
        """Match the name and institution on the same byline and mark literal spelling."""
        expected = author_name_keys(author)
        literal = util.norm_for_match(author).casefold()
        institution_url = f"https://openalex.org/{institution_id}"
        matches: dict[str, bool] = {}
        for authorship in work.get("authorships") or ():
            if not isinstance(authorship, Mapping):
                continue
            profile = authorship.get("author") or {}
            if not isinstance(profile, Mapping):
                continue
            byline = str(authorship.get("raw_author_name") or profile.get("display_name") or "")
            if not expected.intersection(author_name_keys(byline)):
                continue
            if not institution_id or any(isinstance(unit, Mapping) and unit.get("id") == institution_url
                                         for unit in (authorship.get("institutions") or ())):
                ref = re.fullmatch(_AUTHOR_ID, str(profile.get("id") or ""))
                identifier = ref[1] if ref else ""
                exact = util.norm_for_match(byline).casefold() == literal
                matches[identifier] = matches.get(identifier, False) or exact
        return matches

    @classmethod
    def _matched_authorship(cls, work: Mapping[str, Any], author: str, institution_id: str,
                            author_id: str = "") -> bool:
        matches = cls._matching_work_authors(work, author, institution_id)
        return author_id in matches if author_id else bool(matches)

    @classmethod
    def _top_author_from_works(
        cls, works: list[dict], author: str, institution_id: str, direction: str,
    ) -> str:
        """Choose among distinct author IDs using the existing works response only."""
        topic = util.norm_for_match(direction).casefold()
        ranks: dict[str, tuple[bool, int, int, int]] = {}
        for position, work in enumerate(works):
            title = str(work.get("title") or work.get("display_name") or "")
            topic_match = bool(topic and topic in util.norm_for_match(title).casefold())
            for identifier, exact in cls._matching_work_authors(work, author, institution_id).items():
                if identifier:
                    literal, topical, count, first = ranks.get(identifier, (False, 0, 0, -position))
                    ranks[identifier] = (literal or exact, topical + int(topic_match), count + 1, first)
        # With zero or one comparable ID, existing name-and-unit matches suffice.
        return max(ranks, key=ranks.__getitem__) if len(ranks) > 1 else ""

    def _institution_result(
        self, payload: dict, sources: tuple[str, ...], status: ObsStatus,
        error: str, reason: str, request_count: int,
    ) -> ToolResult:
        return ToolResult(tool=self.name, status=status,
            per_source={sid: source_status(sid, status, error=error,
                                          limited=status is ObsStatus.BLOCKED) for sid in sources},
            request=payload, error=error, stop_reason=reason, request_count=request_count,
            retry_allowed=status is ObsStatus.DEGRADED)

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
            except Exception as exc:
                _logger.debug("source %s per_source_limit skipped: %s", source_id, exc)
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
        return self._sources_failure(
            request, sources, status, error, started, latency=latency, request_count=request_count,
        )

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
    for byline_position, authorship in enumerate(work.get("authorships") or [], start=1):
        if not isinstance(authorship, Mapping):
            continue
        author = authorship.get("author") or {}
        name = str(authorship.get("raw_author_name") or author.get("display_name") or "")
        units = [str(institution["display_name"]) for institution in authorship.get("institutions") or ()
                 if isinstance(institution, Mapping) and institution.get("display_name")]
        institutions.extend(units)
        if name:
            affiliations = [util.public_event_text(value, 220)
                            for value in (authorship.get("raw_affiliation_strings") or ())[:4]
                            if isinstance(value, str) and value.strip()]
            row = {
                "name": util.public_event_text(name, 140),
                "institutions": [util.public_event_text(unit, 220)
                                 for unit in util.distinct_ordered(units)[:12]],
                "byline_position": byline_position,
            }
            for key, value in (
                ("display_name", author.get("display_name")),
                ("openalex_author_id", author.get("id")),
                ("orcid", author.get("orcid")),
            ):
                if value:
                    row[key] = util.public_event_text(value, 140)
            if affiliations:
                row["affiliations"] = affiliations
            position = authorship.get("author_position")
            if position in ("first", "middle", "last"):
                row["author_position"] = position
            if authorship.get("is_corresponding") is True:
                row["is_corresponding"] = True
            authorships.append(row)
    language = str(work.get("language") or "en")
    work_ids = work.get("ids") if isinstance(work.get("ids"), Mapping) else {}
    raw_pmcid = str(work_ids.get("pmcid") or "").strip()
    pmcid = ""
    if raw_pmcid:
        tail = raw_pmcid.rstrip("/").rsplit("/", 1)[-1].upper()
        if re.fullmatch(r"PMC[1-9]\d*", tail):
            pmcid = tail
    oa_locations: list[dict[str, str]] = []
    seen_oa: set[str] = set()
    best_loc = work.get("best_oa_location")
    raw_locs = work.get("locations")
    all_locs = [best_loc, *raw_locs] if isinstance(raw_locs, list) else [best_loc]
    for loc in all_locs:
        if not isinstance(loc, Mapping) or loc.get("is_oa") is not True:
            continue
        pdf_url = str(loc.get("pdf_url") or "").strip()
        landing = str(loc.get("landing_page_url") or "").strip()
        entry: dict[str, str] = {}
        if pdf_url.startswith(("https://", "http://")):
            entry["pdf_url"] = pdf_url
        if landing.startswith(("https://", "http://")):
            entry["landing_page_url"] = landing
        key = entry.get("pdf_url") or entry.get("landing_page_url") or ""
        if entry and key not in seen_oa:
            seen_oa.add(key)
            oa_locations.append(entry)
            if not pmcid:
                for cand_url in entry.values():
                    hit = re.search(r"/(PMC[1-9]\d*)(?:/|$)", cand_url, re.I)
                    if hit:
                        pmcid = hit.group(1).upper()
                        break
            if len(oa_locations) >= 8:
                break
    identifiers: dict[str, Any] = {
        "doi": doi,
        "openalex_id": openalex_id,
        "type": work_type,
        "publication_year": work.get("publication_year"),
        "cited_by_count": work.get("cited_by_count"),
        "is_oa": (work.get("open_access") or {}).get("is_oa") is True,
    }
    if pmcid:
        identifiers["pmcid"] = pmcid
    if oa_locations:
        identifiers["oa_locations"] = oa_locations
    return {
        "title": title,
        "url": url,
        "publisher": publisher,
        "publish_date": util.iso_date(publication_date),
        "doc_type": doc_type,
        "source_family": source_family_for(doi=doi, url=url, title=title),
        "language": language,
        "identifiers": identifiers,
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

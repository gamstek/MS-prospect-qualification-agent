"""Crossref REST 适配器（``GET https://api.crossref.org/works``）。

契约见 ``docs/CONTRACTS.md`` §4.2：

* 请求 ``query`` / ``rows`` / ``filter=from-pub-date:...``。
* 解析 DOI、标题、作者、期刊/出版者、``issued`` 日期、``type``、JATS 摘要。
* 状态映射：有记录 ok；明确 0 条 empty；HTTP 429/5xx/超时 degraded；403 blocked；
  响应结构异常 degraded——绝不把失败折叠成 empty。
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Mapping
from urllib.parse import urlencode

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..academic_funding import INDEX_FUNDING_RECORDS, index_funding_line, index_funding_records
from ..academic_identity import author_metadata_lines, author_name_keys
from ..reader import strip_markup
from .base import (
    BaseConnector,
    ConnectorContext,
    HttpRequest,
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
)

BASE_URL = "https://api.crossref.org/works"
DEFAULT_ROWS_LIMIT = 100


class CrossrefConnector(BaseConnector):
    """Crossref ``/works`` 检索与单作品读取。"""

    name = "search_papers"
    connector_type = "crossref"

    def __init__(self, source_ids=("S04",), *, transport=None, timeout: float = 20.0,
                 base_url: str = BASE_URL, mailto: str | None = None) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = float(timeout)
        self.base_url = base_url.rstrip("/")
        self.mailto = mailto if mailto is not None else os.environ.get("MCA_CROSSREF_MAILTO", "")
        self._request_lock = threading.Lock()

    # -- capability ------------------------------------------------------- #
    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "base_url": self.base_url,
            "supports": {
                "entities": ["work", "doi"],
                "filters": ["from-pub-date", "until-pub-date", "type"],
                "query_fields": ["query.author", "query.affiliation", "query.bibliographic"],
                "pagination": "page",
                "fields": ["DOI", "title", "abstract", "author", "container-title",
                           "publisher", "issued", "type"],
                "per_source_limit": DEFAULT_ROWS_LIMIT,
            },
            "access_level": AccessLevel.METADATA.value,
            "automated": True,
            "has_mailto": bool(self.mailto),
        }

    # -- search ----------------------------------------------------------- #
    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        sources = tuple(request.sources or self.source_ids)
        primary = self._primary_source(sources)
        started = time.perf_counter()
        url = self._search_url(request, ctx, primary)
        try:
            response = self._get(url)
        except Exception as exc:
            return self._failure(request, sources, ObsStatus.DEGRADED,
                                 f"Crossref 请求失败: {exc}", started)
        latency = int((time.perf_counter() - started) * 1000)
        mapped = classify_http_status(response.status)
        if mapped is not ObsStatus.OK:
            return self._failure(request, sources, mapped, f"Crossref HTTP {response.status}",
                                 started, latency=latency, body=response.text[:300])
        try:
            payload = response.json()
            works = self._items_of(payload)
        except Exception as exc:
            return self._failure(request, sources, ObsStatus.DEGRADED,
                                 f"Crossref 响应无法解析: {exc}", started, latency=latency)
        items = []
        audit = request.to_dict()
        relation_audit: dict = {}
        author, institution = self._identity_filters(request)
        for rank, work in enumerate(works, start=1):
            affiliation_status = self._author_affiliation_status(work, request)
            if affiliation_status is None:
                if request.card_id == "Q02" and author and institution:
                    from ...runtime.academic_relations import retain_relationship_candidate

                    candidate = self._parse_work(work, primary, rank, ctx)
                    if candidate is not None:
                        retain_relationship_candidate(relation_audit, candidate, author)
                continue
            item = self._parse_work(work, primary, rank, ctx)
            if item is not None:
                if affiliation_status:
                    item.identifiers["author_affiliation_status"] = affiliation_status
                items.append(item)
        if relation_audit:
            audit["discovery_routes"] = {primary: relation_audit}
        if not items:
            per_source = {sid: source_status(sid, ObsStatus.EMPTY, count=0) for sid in sources}
            return self.empty(per_source=per_source, request=audit)
        per_source = {
            sid: source_status(sid, ObsStatus.OK, count=len(items), latency_ms=latency)
            for sid in sources
        }
        return self.ok(items=items, per_source=per_source, request=audit)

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
        doi = _doi_of(request.url)
        if not doi:
            return self.blocked("Crossref 读原件需要 DOI/URL",
                                stop_reason="READ_TARGET_REQUIRED",
                                request=request.to_dict())
        try:
            response = self._get(f"{self.base_url}/{doi}")
        except Exception as exc:
            return self.degraded(f"Crossref 请求失败: {exc}",
                                 per_source={source_id: source_status(
                                     source_id, ObsStatus.DEGRADED, error=str(exc))},
                                 request=request.to_dict())
        mapped = classify_http_status(response.status)
        if mapped is not ObsStatus.OK:
            error = f"Crossref HTTP {response.status}"
            if mapped is ObsStatus.BLOCKED:
                return self.blocked(error, request=request.to_dict(),
                                    per_source={source_id: source_status(
                                        source_id, ObsStatus.BLOCKED, limited=True,
                                        error=error)},
                                    stop_reason="ACCESS_DENIED")
            return self.degraded(error, per_source={source_id: source_status(
                source_id, mapped, error=error)}, request=request.to_dict())
        try:
            payload = response.json()
            work = payload.get("message") if isinstance(payload, Mapping) else None
            if not isinstance(work, Mapping):
                raise ValueError("missing message object")
        except Exception as exc:
            return self.degraded(f"Crossref 响应无法解析: {exc}",
                                 per_source={source_id: source_status(
                                     source_id, ObsStatus.DEGRADED, error=str(exc))},
                                 request=request.to_dict())
        info = _work_info(work)
        abstract = info["abstract"]
        funders = work.get("funder") or ()
        funding = index_funding_records(
            (funder.get("name"), award)
            for funder in funders if isinstance(funder, Mapping)
            and isinstance(funder.get("award"), (tuple, list))
            for award in funder["award"]
        ) if isinstance(funders, (tuple, list)) else []
        if funding:
            info["identifiers"][INDEX_FUNDING_RECORDS] = funding
        text = "\n".join(
            part for part in (
                f"标题：{info['title']}" if info.get("title") else "",
                f"DOI：{info.get('doi')}" if info.get("doi") else "",
                f"出版日：{info['publish_date']}" if info.get("publish_date") else "",
                f"出版者：{info['publisher']}" if info.get("publisher") else "",
                *author_metadata_lines(info["raw"]["authorships"]),
                *(index_funding_line(record) for record in funding),
                f"摘要：{abstract}" if abstract else "",
            ) if part
        ) or abstract
        declared = declared_access_level(ctx, source_id, default=AccessLevel.METADATA)
        document = build_document(
            run_id=str(getattr(ctx, "run_id", "") or ""),
            source_id=source_id,
            url=info["url"] or request.url,
            text=text,
            publisher=info["publisher"],
            title=info["title"],
            doc_type=info["doc_type"],
            source_family=info["source_family"],
            publish_date=info["publish_date"],
            event_date=info["publish_date"],
            fetched_at=str(getattr(ctx, "now", "") or ""),
            access_level=declared if text else AccessLevel.METADATA,
            locator_kind="paragraph" if text else "none",
            language=info["language"],
            identifiers=info["identifiers"],
            raw=info["raw"],
            notes="" if abstract else "Crossref 仅返回元数据，无摘要正文",
        )
        return self.ok(
            per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)},
            documents=[ToolDocument(document=document, text=text)],
            request=request.to_dict(),
        )

    # -- helpers ---------------------------------------------------------- #
    def _get(self, url: str):
        with self._request_lock:
            return self.transport(HttpRequest(url=url, headers=self._headers(), timeout=self.timeout))

    def _headers(self) -> dict[str, str]:
        headers = html_headers()
        headers["Accept"] = "application/json"
        return headers

    def _primary_source(self, sources: tuple[str, ...]) -> str:
        for source_id in sources:
            if source_id in self.source_ids:
                return source_id
        return self.source_ids[0] if self.source_ids else (sources[0] if sources else "S04")

    def _rows(self, request: SearchRequest, ctx: ConnectorContext, source_id: str) -> int:
        try:
            wanted = max(1, int(request.max_results or 10))
        except (TypeError, ValueError):
            wanted = 10
        limit = DEFAULT_ROWS_LIMIT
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
    def _identity_filters(request: SearchRequest) -> tuple[str, str]:
        """Return (author, institution) from explicit filters or entity context."""
        filters = request.filters if isinstance(request.filters, Mapping) else {}
        entity = request.entity if isinstance(request.entity, Mapping) else {}
        author = str(filters.get("author_name") or "").strip()
        institution = str(filters.get("institution") or "").strip()
        if not author:
            author = str(entity.get("canonical_name") or entity.get("name") or "").strip()
        if not institution:
            institution = str(entity.get("primary_unit") or entity.get("unit") or "").strip()
        return author, institution

    @staticmethod
    def _bibliographic_query(query: str, author: str, institution: str) -> str:
        cleaned = str(query or "")
        for value in (author, institution):
            if value:
                cleaned = cleaned.replace(value, " ")
        # Chinese/English quotation marks around the name become stray tokens
        # such as '""'; Crossref may then return zero for an otherwise valid
        # author query.
        for mark in ('"', "'", "“", "”", "‘", "’", "（", "）", "(", ")", "，", ","):
            cleaned = cleaned.replace(mark, " ")
        return " ".join(cleaned.split())

    @staticmethod
    def _name_matches(target: str, candidate: str) -> bool:
        cjk = util.has_cjk(target)
        target_chars = "".join(
            char for char in util.nfkc(target).casefold()
            if char.isalpha() and util.has_cjk(char) == cjk
        )
        candidate_chars = "".join(
            char for char in util.nfkc(candidate).casefold()
            if char.isalpha() and util.has_cjk(char) == cjk
        )
        return bool(
            (target_chars and target_chars == candidate_chars)
            or author_name_keys(target) & author_name_keys(candidate)
        )

    @classmethod
    def _author_affiliation_status(cls, work: Mapping[str, Any],
                                   request: SearchRequest) -> str | None:
        author, institution = cls._identity_filters(request)
        if not author:
            return ""
        affiliation_labels: list[str] = []
        matched_count = 0
        for raw_author in (work.get("author") or []):
            if not isinstance(raw_author, Mapping):
                continue
            given = str(raw_author.get("given") or "")
            family = str(raw_author.get("family") or "")
            name = str(raw_author.get("name") or "")
            if not any(cls._name_matches(author, candidate)
                       for candidate in (f"{given} {family}", f"{family} {given}", name)):
                continue
            matched_count += 1
            affiliation_labels.extend(str(value.get("name") or "")
                                      for value in (raw_author.get("affiliation") or [])
                                      if isinstance(value, Mapping) and value.get("name"))
        if matched_count != 1:
            return None
        if not institution:
            return ""
        target = util.norm_for_match(institution).casefold()
        if any(target == util.norm_for_match(part).casefold()
               for label in affiliation_labels
               for part in (label, *re.split(r"[,，;；\n]", label))):
            return "matched"
        # Crossref often omits affiliations or supplies them in another script.
        # Keep those author hits as leads for the document verifier.
        if any(util.has_cjk(label) == util.has_cjk(institution) for label in affiliation_labels):
            return None
        return "unverified"

    def _search_url(self, request: SearchRequest, ctx: ConnectorContext,
                    source_id: str) -> str:
        author, institution = self._identity_filters(request)
        params: dict[str, str] = {
            "rows": str(self._rows(request, ctx, source_id)),
        }
        # Crossref supports field-scoped queries.  Sending a long Chinese query
        # as free text matches unrelated education/engineering papers; use the
        # PI and affiliation fields and keep only the topical remainder as
        # bibliographic text.
        if author:
            params["query.author"] = author
            # A long topical query diluted the author field and surfaced
            # unrelated Chinese education/engineering papers.  Query the author
            # directly, then post-filter the returned author list.  Topic is
            # used later by the reading/clip layer, not as a Crossref OR term.
            params["query"] = author
            # Crossref's query.affiliation is strict; Chinese affiliations
            # commonly return zero even when the author is indexed.  Use it
            # only for ASCII/English affiliations.
            if institution and not util.has_cjk(institution):
                params["query.affiliation"] = institution
        else:
            params["query"] = request.query or ""
        filters: list[str] = []
        year = (request.year or "").strip()
        if year:
            filters.append(f"from-pub-date:{_year_start(year)}")
        for key in ("from-pub-date", "until-pub-date", "type"):
            value = request.filters.get(key) if isinstance(request.filters, Mapping) else None
            if value:
                filters.append(f"{key}:{value}")
        if filters:
            params["filter"] = ",".join(util.distinct_ordered(filters))
        if self.mailto:
            params["mailto"] = str(self.mailto)
        return f"{self.base_url}?{urlencode(params)}"

    @staticmethod
    def _items_of(payload: Any) -> list[dict]:
        if not isinstance(payload, Mapping):
            raise ValueError("response is not a JSON object")
        message = payload.get("message")
        if not isinstance(message, Mapping):
            raise ValueError("response has no message object")
        items = message.get("items")
        if not isinstance(items, list):
            raise ValueError("response has no items list")
        return [item for item in items if isinstance(item, Mapping)]

    def _parse_work(self, work: Mapping[str, Any], source_id: str, rank: int,
                    ctx: ConnectorContext) -> Any:
        info = _work_info(work, include_positions=True)
        if not info["title"]:
            return None
        declared = declared_access_level(ctx, source_id, default=AccessLevel.METADATA)
        return build_item(
            title=info["title"],
            url=info["url"],
            publisher=info["publisher"],
            source_id=source_id,
            source_family=info["source_family"],
            publish_date=info["publish_date"],
            event_date=info["publish_date"],
            doc_type=info["doc_type"],
            access_level=declared,
            snippet=util.clip(info["abstract"], 320) if info["abstract"] else "",
            rank=rank,
            identifiers={**info["identifiers"], **(
                {"abstract_text": util.redact_pii(info["abstract"])[:3600]} if info["abstract"] else {})},
            raw=info["raw"],
        )

    def _failure(self, request: SearchRequest, sources: tuple[str, ...], status: ObsStatus,
                 error: str, started: float, *, latency: int | None = None,
                 body: str = "") -> ToolResult:
        try:
            mapped = ObsStatus(str(status))
        except ValueError:
            mapped = ObsStatus.DEGRADED
        if latency is None:
            latency = int((time.perf_counter() - started) * 1000)
        text = error + (f" | body={body}" if body else "")
        per_source = {
            sid: source_status(sid, mapped, error=text,
                               limited=mapped is ObsStatus.BLOCKED, latency_ms=latency)
            for sid in (sources or self.source_ids)
        }
        if mapped is ObsStatus.BLOCKED:
            return self.blocked(text, per_source=per_source, request=request.to_dict(),
                                stop_reason="ACCESS_DENIED")
        return self.degraded(text, per_source=per_source, request=request.to_dict())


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


def _date_parts(value: Any) -> str | None:
    """Crossref ``issued``/``published`` 的 date-parts 转 ISO 日期。"""
    if not isinstance(value, Mapping):
        return None
    parts = value.get("date-parts")
    if not isinstance(parts, list) or not parts:
        return None
    first = parts[0]
    if not isinstance(first, (list, tuple)) or not first:
        return None
    numbers = [int(part) for part in first if isinstance(part, int)]
    if not numbers:
        return None
    year = numbers[0]
    month = numbers[1] if len(numbers) > 1 else 1
    day = numbers[2] if len(numbers) > 2 else 1
    try:
        return f"{year:04d}-{month:02d}-{day:02d}"
    except (TypeError, ValueError):
        return None


def _first(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


def _work_info(work: Mapping[str, Any], *, include_positions: bool = False) -> dict:
    doi = str(work.get("DOI") or "")
    title = util.norm_text(strip_markup(_first(work.get("title"))))
    publisher = str(work.get("publisher") or _first(work.get("container-title")) or "")
    journal = _first(work.get("container-title"))
    published = (
        _date_parts(work.get("issued"))
        or _date_parts(work.get("published-print"))
        or _date_parts(work.get("published-online"))
        or _date_parts(work.get("published"))
        or _date_parts(work.get("created"))
    )
    abstract = strip_markup(str(work.get("abstract") or ""))
    crossref_type = str(work.get("type") or "")
    doc_type = DocType.PAPER if crossref_type not in {
        "dataset", "component", "peer-review", "standard"} else DocType.OTHER
    url = str(work.get("URL") or "") or (f"https://doi.org/{doi}" if doi else "")
    authorships: list[dict] = []
    for byline_position, author in enumerate(work.get("author") or [], start=1):
        if not isinstance(author, Mapping):
            continue
        name = " ".join(
            part for part in (
                str(author.get("given") or "").strip(),
                str(author.get("family") or "").strip(),
            ) if part
        ) or str(author.get("name") or "")
        if name:
            units = [str(value["name"]) for value in author.get("affiliation") or ()
                     if isinstance(value, Mapping) and value.get("name")]
            row = {
                "name": util.public_event_text(name, 140),
                "institutions": [util.public_event_text(unit, 220)
                                 for unit in util.distinct_ordered(units)[:12]],
            }
            if include_positions:
                row["byline_position"] = byline_position
            if author.get("sequence") in ("first", "additional"):
                row["author_position"] = author["sequence"]
            if author.get("ORCID"):
                row["orcid"] = util.public_event_text(author["ORCID"], 140)
            authorships.append(row)
    return {
        "title": title,
        "url": url,
        "publisher": publisher,
        "publish_date": util.iso_date(published),
        "doc_type": doc_type,
        "source_family": source_family_for(doi=doi, url=url, title=title),
        "abstract": abstract,
        "language": str(work.get("language") or "en"),
        "identifiers": {
            "doi": doi.lower(),
            "type": crossref_type,
            "container_title": journal,
            "volume": work.get("volume"),
            "issue": work.get("issue"),
            "page": work.get("page"),
            "cited_by_count": work.get("is-referenced-by-count"),
        },
        "raw": {
            "doi": doi.lower(),
            "type": crossref_type,
            "authors": [row["name"] for row in authorships],
            "authorships": authorships[:50],
            "container_title": journal,
            "publisher": publisher,
            "is-referenced-by-count": work.get("is-referenced-by-count"),
            "subject": list(work.get("subject") or ())[:10],
        },
    }


__all__ = ["BASE_URL", "DEFAULT_ROWS_LIMIT", "CrossrefConnector"]

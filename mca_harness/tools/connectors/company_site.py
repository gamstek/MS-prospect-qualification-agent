"""Discover company articles through registered public site search forms."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from itertools import zip_longest
from typing import Mapping
from urllib.parse import urlencode, urldefrag, urljoin, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus, RC
from ..reader import decode_body, looks_like_challenge
from ..web_search import is_public_result
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, SearchRequest, ToolResult, TransportError,
    build_item, classify_http_status, html_headers, make_result, source_status, urllib_transport,
)


class _ArticleLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.href = ""
        self.title = ""
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            fields = dict(attrs)
            self.href = fields.get("href") or ""
            self.title = fields.get("title") or ""
            self.text = []

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            title = util.norm_text(self.title or "".join(self.text))
            if title:
                self.links.append((self.href, title))
            self.href = ""

    def handle_data(self, data):
        if self.href:
            self.text.append(data)


def _aliases(record: Mapping) -> tuple[str, ...]:
    return tuple(name for name in (record.get("name"), *record.get("aliases", ())) if name)


def _matches_name(value: str, record: Mapping) -> bool:
    return util.norm_for_match(value) in {util.norm_for_match(name) for name in _aliases(record)}


class CompanySiteConnector(BaseConnector):
    connector_type = "company_site_directory"

    def __init__(self, *, sources: Mapping, transport=None, provider=None, timeout: float = 8) -> None:
        super().__init__(source_ids=tuple(sources))
        self.sources = dict(sources)
        self.transport = transport or urllib_transport
        self.provider = provider
        self.timeout = timeout

    def capability(self) -> dict:
        return {**super().capability(), "automated": True, "provider": self.connector_type,
                "supports": {"entities": ["company", "execution_unit"], "filters": ["execution_unit"],
                             "fields": ["title", "url", "execution_unit"], "per_source_limit": 10},
                "note": "公司官网站内检索只发现原件，索引时间及关键词均不作为证据"}

    def _scope(self, request: SearchRequest) -> tuple[Mapping | None, tuple, bool]:
        if request.track != "industry" or request.card_id != "Q08":
            return None, (), False
        source = self.sources.get(self._sources_of(request)[0])
        name = str(request.entity.get("canonical_name") or "")
        if not source or not name:
            return None, (), False
        company = next((site for site in source.supports.get("companies", ()) if _matches_name(name, site)), None)
        if company is None:
            return None, (), False
        units = tuple(company.get("units", ()))
        scope = request.opportunity
        execution = str(scope.get("execution_unit") or "")
        site = str(scope.get("site") or "")
        for candidate in (execution, site):
            match = next((unit for unit in units if candidate and _matches_name(candidate, unit)), None)
            if match is not None:
                return company, (match,), True
        if execution and not _matches_name(execution, company):
            return company, (), True
        return company, units, False

    def supports_search(self, request: SearchRequest) -> bool:
        company, units, _scoped = self._scope(request)
        if company and units:
            return True
        if (self.provider is not None and request.track == "industry" and request.card_id == "Q08"
                and str(request.entity.get("canonical_name") or "").strip()):
            return True
        return False

    def _search_via_provider(self, request: SearchRequest, ctx: ConnectorContext,
                             source_id: str, payload: dict) -> ToolResult:
        name = str(request.entity.get("canonical_name") or "").strip()
        execution = str(request.opportunity.get("execution_unit") or "").strip()
        site = str(request.opportunity.get("site") or "").strip()
        scope_hint = execution or site
        parts = [name]
        if scope_hint and scope_hint not in name:
            parts.append(scope_hint)
        parts.append("官网 研发 实验室 中试 检测")
        query = " ".join(parts)
        limit = max(1, min(request.max_results, 10))
        payload["discovery_routes"] = {source_id: {"provider": "company_site_web_discovery",
                                                    "query": query}}
        if self.provider is None or not getattr(self.provider, "is_configured", lambda: True)():
            return self._result(source_id, ObsStatus.BLOCKED, payload, 0,
                                error="缺少通用网页发现凭据，无法动态发现企业官网")
        try:
            response = self.provider.search(query, count=limit)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return self._result(source_id, ObsStatus.DEGRADED, payload, 1, error=str(exc))
        if response.status is not ObsStatus.OK:
            return self._result(source_id, response.status, payload, 1, error=response.error)
        items = []
        seen: set[str] = set()
        for hit in response.hits:
            url = str(getattr(hit, "url", "") or "").strip()
            title = util.norm_text(str(getattr(hit, "title", "") or ""))
            if not url or not title or not is_public_result(url):
                continue
            if ctx.policy is not None and not ctx.policy.domain_allowed(url):
                continue
            key = util.url_key(url)
            if key in seen:
                continue
            seen.add(key)
            host = urlsplit(url).hostname or ""
            identifiers = {"discovery_domain": host, "discovery_route": "company_site_web_discovery",
                           "entity_site": True}
            if scope_hint:
                identifiers["candidate_execution_unit"] = scope_hint
            items.append(build_item(
                title=title, url=url, source_id=source_id,
                publisher=str(getattr(hit, "site_name", "") or name),
                source_family=f"web:{host}", doc_type=DocType.NEWS,
                access_level=AccessLevel.METADATA,
                publish_date=getattr(hit, "published_at", None),
                snippet=str(getattr(hit, "snippet", "") or ""),
                rank=len(items) + 1, identifiers=identifiers))
            if len(items) >= limit:
                break
        if items:
            return self._result(source_id, ObsStatus.OK, payload, 1, items=items)
        return self._result(source_id, ObsStatus.EMPTY, payload, 1)

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = self._sources_of(request)[0]
        payload = request.to_dict()
        company, units, scoped = self._scope(request)
        if not company or not units:
            if (self.provider is not None and request.track == "industry" and request.card_id == "Q08"
                    and str(request.entity.get("canonical_name") or "").strip()):
                return self._search_via_provider(request, ctx, source_id, payload)
            return self._result(source_id, ObsStatus.BLOCKED, payload, 0,
                                error="未登记此公司或执行单元的站内检索")
        endpoint = str(company["search_url"])
        host = urlsplit(endpoint).hostname

        def allowed(url: str) -> bool:
            return (is_public_result(url) and urlsplit(url).scheme == "https"
                    and urlsplit(url).hostname == host
                    and (ctx.policy is None or ctx.policy.domain_allowed(url)))

        if not allowed(endpoint):
            return self._result(source_id, ObsStatus.BLOCKED, payload, 0,
                                error="公司检索域不在本批白名单", reason=RC.P_POLICY_DENIED)

        attempts = []
        payload["discovery_routes"] = {source_id: {"provider": "official_company_article",
                                                    "domain": host, "searches": attempts}}
        # Try an initial keyword for each unit first, then any broader topic. The
        # host already charged the first HTTP request and owns every extra charge.
        primary = [(unit, unit["scoped_keyword" if scoped else "keyword"]) for unit in units]
        extra = [] if scoped else [(unit, keyword) for unit in units for keyword in unit.get("extra_keywords", ())]
        planned = (primary + extra)[:3]
        by_unit: dict[str, list] = {unit["name"]: [] for unit in units}
        requests = 0
        had_error = False
        budget_limited = False
        for unit, keyword in planned:
            if requests and ctx.reserve_request is not None and not ctx.reserve_request():
                attempts.append({"query": keyword, "unit": unit["name"], "status": "budget"})
                budget_limited = True
                break
            url = f"{endpoint}?{urlencode({company.get('query_param', 'keyword'): keyword})}"
            attempt = {"query": keyword, "unit": unit["name"], "url": url}
            attempts.append(attempt)
            requests += 1
            try:
                response = self.transport(HttpRequest(url, headers=html_headers(), timeout=self.timeout,
                                                      redirect_allowed=allowed))
            except (OSError, TransportError):
                attempt["status"] = "degraded"
                had_error = True
                continue
            final_url = response.url or url
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK or not allowed(final_url):
                attempt["status"] = status.value if status is not ObsStatus.OK else "blocked"
                had_error = True
                continue
            content = decode_body(response.body, response.content_type)
            if not content or looks_like_challenge(content[:1000]):
                attempt["status"] = "unknown_empty"
                had_error = True
                continue
            candidates = self._article_candidates(content, final_url, allowed, company, unit, keyword, scoped)
            by_unit[unit["name"]].append(candidates)
            attempt.update(status="ok" if candidates else "empty", hits=len(candidates))

        items = []
        seen: set[str] = set()
        limit = max(1, min(request.max_results, 10))
        unit_mentions = {unit["name"]: list(_aliases(unit)) for unit in units}
        unit_candidates = []
        for searches in by_unit.values():
            unit_candidates.append([candidate for wave in zip_longest(*searches)
                                    for candidate in wave if candidate is not None])
        for group in zip_longest(*unit_candidates):
            for candidate in group:
                if candidate is None:
                    continue
                url, title, name, mention, candidate_unit = candidate
                key = util.url_key(url)
                if key in seen:
                    continue
                seen.add(key)
                identifiers = {"discovery_domain": host, "discovery_route": "official_company_article",
                               "entity_site": True, "candidate_execution_unit": candidate_unit,
                               "candidate_execution_unit_mentions": unit_mentions[candidate_unit]}
                if name:
                    identifiers.update(execution_unit=name, execution_unit_mention=mention)
                items.append(build_item(
                    title=title, url=url, source_id=source_id, publisher=str(company["name"]),
                    source_family=f"web:{host}", doc_type=DocType.NEWS, access_level=AccessLevel.METADATA,
                    rank=len(items) + 1, identifiers=identifiers))
                if len(items) >= limit:
                    break
            if len(items) >= limit:
                break

        if items:
            return self._result(source_id, ObsStatus.OK, payload, requests, items=items)
        if budget_limited:
            return self._result(source_id, ObsStatus.BLOCKED, payload, requests,
                                error="站内检索预算不足", reason=RC.P_BUDGET_EXHAUSTED)
        return self._result(source_id, ObsStatus.DEGRADED if had_error else ObsStatus.EMPTY, payload, requests,
                            error="站内检索未取得可判读结果" if had_error else None)

    @staticmethod
    def _article_candidates(html, page_url, allowed, company, unit, keyword, scoped):
        parser = _ArticleLinks()
        parser.feed(html)
        parser.close()
        candidates = []
        for href, title in parser.links:
            try:
                url = urldefrag(urljoin(page_url, href)).url
                path = urlsplit(url).path
            except ValueError:
                continue
            if not allowed(url) or not re.fullmatch(company["article_path"], path) or keyword not in title:
                continue
            if any(term in title for term in unit.get("excluded_title_terms", ())):
                continue
            mentions = [(known["name"], alias) for known in company["units"]
                        for alias in _aliases(known) if alias in title]
            identified = {name for name, _alias in mentions}
            if (identified and identified != {unit["name"]}) or (scoped and not identified):
                continue
            mention = max((alias for _name, alias in mentions), key=len, default="")
            candidates.append((url, title, unit["name"] if mention else "", mention, unit["name"]))
        terms = unit.get("title_terms", ())
        return sorted(candidates, key=lambda item: (not item[2], next(
            (i for i, term in enumerate(terms) if term in item[1]), len(terms))))

    def _result(self, source_id, status, payload, requests, *, items=(), error=None, reason=None):
        return make_result(self.name, status, items=items, request=payload, request_count=requests,
                           per_source={source_id: source_status(source_id, status, count=len(items),
                                                                error=error, limited=status is ObsStatus.BLOCKED)},
                           error=error, stop_reason=reason)

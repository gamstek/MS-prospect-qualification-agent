"""Search public originals against an already observed investment project."""

from __future__ import annotations

import re
from dataclasses import replace
from decimal import Decimal
from urllib.parse import urlencode, urljoin, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..base import (AnchorLinkParser, HttpRequest, TransportError, aggregate_results,
                    build_item, combine_status, extract_anchor_links, html_headers,
                    source_status, urllib_transport)
from ..reader import decode_body, looks_like_challenge
from ..web_search import SEARCH_ACCESS_STOPS
from .bocha import BochaSearchConnector
from .cninfo import CninfoConnector


_CAPACITY = re.compile(r"(\d+(?:\.\d+)?)万吨")
_SITE_PHASE = re.compile(r"^[（(【\[]?(?:第?[一二三四五六七八九十0-9]+期|扩建|扩产)")
_ACTION = re.compile(r"验收|转产|试运行|试生产|调试|运行记录|投用|投运|投产|结项|计量|校准|检定|控制系统|检测|"
                     r"质量控制|检验|预算|概算|购置|采购|招标|中标|募集|可使用状态|环境影响|环评|基地|运行台账|续采|采购意向")
_OUTCOME = re.compile(r"转产前|竣工(?:环境保护|环保)?验收|已.{0,5}(?:投产|投入运行|正式运行|结项)|达到.{0,5}可使用状态|"
                      r"完成.{0,5}(?:计量校准|检定)|开发实施.{0,8}控制系统|开标时间|投标截止")
_SITE_SEARCH_TERMS = {
    "acceptance": "竣工验收 履约验收 验收报告",
    "calibration": "计量检定 校准证书 仪器",
    "operation": "试运行 联动调试 运行台账",
    "procurement": "采购意向 招标 续采",
}
PROJECT_EVIDENCE_TOPICS = {
    "acceptance": ("竣工环境保护验收 验收报告 转产", r"验收|竣工|调试", ("direction",)),
    "equipment": ("运行台账 检测设备 计量校准 运行记录", r"运行|设备|校准|计量|检定|调试",
                  ("automation", "integration")),
    "equipment_budget": ("检测仪器 设备购置 投资概算 专项预算", r"预算|概算|投资构成|资金用途|购置",
                         ("purchasing_power",)),
    "procurement": ("采购意向 招标 询比 成交 窗口", r"采购|招标|中标|成交|询比|采购意向", ("willingness",)),
}
_DECLARED_PROJECT_ALIAS = re.compile(
    r"""[“"'「]([^”"'」]{12,80})[”"'」]\s*[(（]以下(?:简称|称为)\s*[“"'「]([^”"'」]{6,45})[”"'」]\s*[)）]"""
)


class _ArchiveLinks(AnchorLinkParser):
    def __init__(self) -> None:
        super().__init__()
        self.has_results_box = False
        self.result_links: list[tuple[str, str]] = []
        self._div_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            if self._div_depth:
                self._div_depth += 1
            elif "news-box" in (dict(attrs).get("class") or "").split():
                self._div_depth = 1
                self.has_results_box = True
        super().handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        count = len(self.links)
        super().handle_endtag(tag)
        if self._div_depth and len(self.links) > count:
            attrs, inner = self.links[-1]
            href = attrs.get("href") or ""
            title = util.norm_text(attrs.get("title") or inner)
            if href and title:
                self.result_links.append((href, title))
        if tag == "div" and self._div_depth:
            self._div_depth -= 1


def project_key(value: str) -> str:
    text = re.sub(r"\s+", "", util.nfkc(value or "")).replace(",", "")
    text = _CAPACITY.sub(lambda m: f"{Decimal(m[1]) * 10000:.0f}吨", text)
    return util.norm_for_match(re.sub(r"年产(?=\d)", "", text)).casefold()


def project_titles(title: str, *, budget_row: bool, owner_alias: str = "") -> tuple[str, ...]:
    """Keep size and phase in the alias so a nearby project cannot inherit evidence."""
    value = util.norm_text(title)
    if not budget_row:
        return (value,)
    capacity = re.search(r"(?:年产)?[\d.,]+(?:万)?吨", value)
    if capacity:
        return tuple(util.distinct_ordered((value, value[capacity.start():])))
    bare = value.removeprefix(owner_alias).strip()
    if bare != value and len(project_key(bare)) >= 12:
        return value, bare
    return (value,)


def project_in(text: str, scope: dict) -> bool:
    reference = str(scope.get("project_id") or "")
    if reference and re.search(rf"(?<![\w-]){re.escape(reference)}(?![\w-])", util.nfkc(text), re.I):
        return True
    haystack = project_key(text)
    for alias in scope.get("titles", ()):
        needle = project_key(alias)
        if len(needle) >= 12 and any(not _SITE_PHASE.match(haystack[m.end():]) for m in re.finditer(re.escape(needle), haystack)):
            return True
    return False


def declared_project_scope(text: str, scope: dict) -> dict:
    aliases = util.distinct_ordered(
        util.norm_text(alias) for title, alias in _DECLARED_PROJECT_ALIAS.findall(util.nfkc(text))
        if project_in(title, scope) and len(project_key(alias)) >= 12
    )
    if not aliases:
        return scope
    return {**scope, "titles": tuple(util.distinct_ordered((*scope["titles"], *aliases)))}


def project_publisher(url: str, policy) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(policy and parts.scheme == "https" and parts.hostname and not parts.username and not parts.password
                and policy.domain_allowed(url) and (util.official_cn_domain_rank(url) < 3
                or util.domain_of(url) in (policy.get("first_party_publishers", ()) or ())))


def parent_acceptance_matches(text: str, scope: dict, *, require_site: bool = True) -> bool:
    parent = scope.get("parent_title")
    if scope.get("evidence_topic") != "acceptance" or not parent or "验收" not in text:
        return False
    body = project_key(text)
    site = project_key(scope.get("site", ""))
    # Permit and acceptance originals may use district and city prefixes for the same street address.
    address = re.fullmatch(r"(?:[^\d]{1,30}[省市区县镇])?([^省市区县镇]{2,18}(?:路|街|巷|大道)\d{1,6}号)", site)
    present = bool(site and (site in body or (address and address[1] in body)))
    return project_key(parent) in body and (present or not require_site)


def project_attachment_links(html: str, url: str, policy, *, environment: bool = False) -> list[dict]:
    links = {}
    accepted_titles = (r"环评|环境影响报告|审批决定|批复" if environment else
                       r"验收报告|监测报告|校准证书|运行台账|检测报告|设备清单|采购附件|投资概算")
    for attrs, inner in extract_anchor_links(html):
        href = attrs.get("href") or ""
        title = util.norm_text(attrs.get("title") or inner)
        if not href or not title:
            continue
        candidate = urljoin(url, href)
        parts = urlsplit(candidate)
        if (parts.hostname != urlsplit(url).hostname or not parts.path.lower().endswith(".pdf")
                or parts.fragment or not project_publisher(candidate, policy)
                or not re.search(accepted_titles, title)):
            continue
        links.setdefault(candidate, {"url": candidate, "title": title[:150], "expected_type": "pdf"})
        if len(links) == 3:
            break
    return list(links.values())


class ProjectTraceConnector(BochaSearchConnector):
    def __init__(self, source_ids=("S41",), *, provider, transport=None):
        super().__init__(source_ids=source_ids, provider=provider)
        self.transport = transport or urllib_transport
        self.connector_type = "project_trace"

    @classmethod
    def _relevance_score(cls, hit, request, source_id=""):
        scope = request.filters.get("verified_project_scope") or {}
        excerpt = f"{hit.title} {hit.snippet}"
        if not _ACTION.search(excerpt):
            return None
        if not project_in(excerpt, scope):
            return 1 if parent_acceptance_matches(excerpt, scope, require_site=False) else None
        if (topic := PROJECT_EVIDENCE_TOPICS.get(scope.get("evidence_topic"))) and not re.search(topic[1], excerpt):
            return None
        return 3 + 4 * project_in(hit.title, scope) + 4 * bool(_OUTCOME.search(excerpt))

    @staticmethod
    def _doc_type(hit, source_id):
        return DocType.PROJECT_RECORD

    def _domain_for(self, request, source_id):
        return str(request.filters.get("query_domain") or "")

    def search(self, request, ctx):
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        scope = request.filters.get("verified_project_scope") or {}
        if not scope.get("titles"):
            return self.blocked("须先回读同项目官方原件或年报预算行", stop_reason="P_DEPENDENCY_UNMET")
        sid = (request.sources or self.source_ids)[0]
        alias = scope["titles"][-1]
        archive = scope.get("archive") or {}
        if (topic := scope.get("evidence_topic")) in PROJECT_EVIDENCE_TOPICS:
            terms = PROJECT_EVIDENCE_TOPICS[topic][0]
            seed = (scope.get("parent_title") or alias) if topic == "acceptance" else alias
            queries = ((f'"{seed}" "{scope["subject"]}" {terms}', "", topic),)
        elif scope.get("kind") == "site":
            archives = (("经营业绩", "archive", ""), ("设备工程部", "archive", "")) if archive else ()
            queries = (*archives, *((f'"{alias}" {terms}', "", topic) for topic, terms in _SITE_SEARCH_TERMS.items()))
        elif scope.get("security_code"):
            queries = ((f'{scope["issuer"]} 募集说明书', "prospectus", ""),
                       (f'{scope["issuer"]} 半年度报告', "interim_report", ""),
                       (f'"{alias}" 验收 结项 检测设备 采购', "", ""))
        else:
            queries = ((f'"{alias}" 验收 结项 采购 进度', "", ""),
                       (f'"{alias}" 检测设备 采购 招标 报价', "", ""))
        results = []
        for index, (query, domain, topic) in enumerate(queries):
            if index and ctx.reserve_request is not None and not ctx.reserve_request():
                break
            if domain == "archive":
                results.append(self._archive(archive, query, sid, ctx))
                continue
            if domain in {"prospectus", "interim_report"}:
                label = "募集说明书" if domain == "prospectus" else "半年度报告"
                results.append(self._filing(request, query, sid, ctx, label))
                continue
            attempt = replace(request, query=query, max_results=min(12, request.max_results),
                              filters={**request.filters, "query_domain": domain})
            result = super().search(attempt, ctx)
            result.items = [item for item in result.items if project_publisher(item.url, ctx.policy)]
            if result.status is ObsStatus.OK:
                result.status = ObsStatus.OK if result.items else ObsStatus.EMPTY
                result.per_source[sid] = source_status(sid, result.status, count=len(result.items))
            for item in result.items:
                item.identifiers["discovery_route"] = "project_trace"
                if topic:
                    item.identifiers["evidence_topic"] = topic
            results.append(result)
            if result.stop_reason in SEARCH_ACCESS_STOPS:
                break
        payload = request.to_dict()
        tried = queries[:len(results)]
        providers = {"archive": "company_archive", "prospectus": "cninfo", "interim_report": "cninfo", "": "bocha"}
        actual = tuple(util.distinct_ordered(providers[route] for _, route, _ in tried))
        steps = {topic or query: {"status": result.status.value, "count": len(result.items),
                                 "error": result.error, "provider": providers[route], "query": query}
                 for (query, route, topic), result in zip(tried, results)}
        payload["discovery_routes"] = {sid: {
            "provider": actual[0] if len(actual) == 1 else "mixed",
            "queries": [query for query, _, _ in tried],
            "request_providers": [providers[route] for _, route, _ in tried],
            "steps": steps,
        }}
        merged = aggregate_results(self.name, results, request=payload)
        if scope.get("kind") == "site":
            # Keep the leading result from each route ahead of repeated results for just one activity.
            ranked = {}
            for result in results:
                for index, item in enumerate(result.items):
                    key = util.url_key(item.url)
                    current = ranked.get(key)
                    candidate = (index, not item.identifiers.get("evidence_topic"), item)
                    if current is None or candidate[:2] < current[:2]:
                        ranked[key] = candidate
            merged.items = [item for _, _, item in sorted(ranked.values(), key=lambda entry: entry[:2])]
        merged.items = merged.items[:min(10, request.max_results)]
        merged.status = combine_status(steps, item_count=len(merged.items))
        merged.per_source[sid] = source_status(sid, merged.status, count=len(merged.items), error=merged.error)
        merged.retry_allowed = False
        return merged

    def _archive(self, archive: dict, keyword: str, sid: str, ctx):
        endpoint = archive["search_url"]
        host = urlsplit(endpoint).hostname

        def allowed(url):
            return project_publisher(url, ctx.policy) and urlsplit(url).hostname == host

        try:
            url = f"{endpoint}?{urlencode({archive.get('query_param', 'keyword'): keyword})}"
            response = self.transport(HttpRequest(url=url, headers=html_headers(), timeout=8, redirect_allowed=allowed))
            final_url = response.url or url
            content = decode_body(response.body, response.content_type)
            if response.status != 200 or not allowed(final_url) or looks_like_challenge(content[:1500]):
                raise ValueError("unusable company index")
        except (OSError, TransportError, ValueError):
            return self.degraded("公司官网归档暂不可读",
                                 per_source={sid: source_status(sid, ObsStatus.DEGRADED)})
        parser = _ArchiveLinks()
        parser.feed(content)
        items = []
        seen = set()
        # Results may display an abbreviated title, with the keyword beyond the cut.
        candidates = (parser.result_links if parser.has_results_box else
                      [(href, title) for href, title in parser.links if keyword in title])
        for href, title in candidates:
            link = urljoin(final_url, href)
            if (link in seen or not allowed(link)
                    or not re.fullmatch(archive["article_path"], urlsplit(link).path)):
                continue
            seen.add(link)
            items.append(build_item(title=title, url=link, source_id=sid, publisher=host or "",
                                    access_level=AccessLevel.METADATA, doc_type=DocType.PROJECT_RECORD,
                                    rank=len(items) + 1, identifiers={"discovery_route": "project_archive"}))
            if len(items) == 1:
                break
        status = ObsStatus.OK if items else ObsStatus.EMPTY
        return self.ok(items=items, per_source={sid: source_status(sid, status, count=len(items))}) if items else \
            self.empty(per_source={sid: source_status(sid, status, count=0)})

    def _filing(self, request, query, sid, ctx, title_label):
        connector = CninfoConnector(source_ids=(sid,), transport=self.transport)
        result = connector.search(replace(request, query=query, max_results=12), ctx)
        if result.status is not ObsStatus.OK:
            return result
        result.items = [item for item in result.items if title_label in item.title and "摘要" not in item.title][:1]
        result.status = ObsStatus.OK if result.items else ObsStatus.EMPTY
        result.per_source[sid] = source_status(sid, result.status, count=len(result.items))
        for item in result.items:
            item.doc_type = DocType.PROJECT_RECORD
            item.identifiers["discovery_route"] = "issuer_filing"
        return result

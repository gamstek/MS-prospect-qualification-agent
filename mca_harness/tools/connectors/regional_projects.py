"""Public regional awards, co-built platforms, allocations and equipment notices."""

from __future__ import annotations

import re
from dataclasses import replace
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..base import (HttpRequest, TransportError, aggregate_results, build_item, html_headers, make_result, source_status,
                    urllib_transport)
from ..reader import decode_body, looks_like_challenge
from ..web_search import SEARCH_ACCESS_STOPS
from .bocha import BochaSearchConnector


_PLATFORM = re.compile(r"[\u4e00-\u9fffA-Za-z0-9·（）()\-]{3,46}(?:实验室|研究院|创新中心|中试基地|研发平台|对外共享平台|研究中心|项目)")
_AREA = re.compile(r"^(北京|天津|上海|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|河南|湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|内蒙古|广西|西藏|宁夏|新疆)")
TOPICS = {
    "partnership": (r"共建|联合创建|联合建设|建设协议|揭牌|联合成立", "校地共建 联合创建 揭牌"),
    "approval": (r"立项|批复|重点(?:在建|建设|储备)?项目|认定名单|科技创新布局", "重点项目 立项"),
    "funding": (r"预算|经费|拨款|资金|绩效", "预算 专项资金"),
    "procurement": (r"采购|询价|招标|比选|成交|招募供应商", "科研仪器 设备采购 意向 招标 询价 成交"),
}
_REGIONAL_GRANT_QUERIES = {
    "approval": "科技计划项目 立项名单 项目负责人",
    "funding": "国家重要科技计划 地方匹配资金 项目清单",
}
_REGIONAL_GRANT_NOTICES = {
    "approval": re.compile(r"立项(?:名单|清单|结果|通知|项目)|拟立项|项目(?:立项|公示|批复)|科技计划项目.{0,16}(?:清单|名单)"),
    "funding": re.compile(r"地方匹配资金|配套资金.{0,12}(?:清单|名单)|资金.{0,12}(?:下达|拨付|分配)|经费分配"),
}
_REGIONAL_ISSUER = re.compile(r"科学技术(?:委员会|厅|局)|科技(?:局|厅|委)|财政(?:厅|局)|人民政府")
_REGIONAL_GRANT_LIST = re.compile(r"名单|清单|公示|通知|结果公告")
_NATIONAL_RESEARCH_BODY = re.compile(r"^(?:中国科学院|中国工程院|中国地质科学院)")
_EQUIPMENT = re.compile(r"仪[器表]|设备|试验机|制样|检测系统|测试系统|分析系统|工作站|耗材")
_CLOSED = re.compile(r"结果|中标|成交|中选|流标|终止|废标|合同|验收")
REGIONAL_TOTAL = re.compile(
    r"(?:全区|全市|全省|区本级|市本级|省本级)[^。；\n]{0,25}(?:科技资金|科学技术支出|科技经费|财政科技投入|科创资金)|"
    r"(?:安排|统筹)(?:本年|年度)?(?:财政)?(?:科技资金|科创资金|科学技术支出|科技投入)\s*(?:人民币)?[\d,.]+\s*[万亿]?元"
)
NAMED_ALLOCATION = re.compile(r"(?:专项经费|项目经费|项目预算|财政资助|专项拨款|设备购置费|下达资金|实际拨付|核定经费|资助金额|补助资金)")


def project_hint(value: str | None) -> str:
    value = (value or "").strip()
    return value if _PLATFORM.fullmatch(value) else ""


def regional_publisher(url: str, policy) -> bool:
    parts = urlsplit(url)
    host = util.domain_of(url)
    return bool(policy and parts.scheme == "https" and not parts.username and not parts.password
                and host and policy.domain_allowed(url) and (host.endswith((".gov.cn", ".edu.cn", ".ac.cn"))
                or host in (policy.get("first_party_publishers", ()) or ())))


def region_names(policy, project: str) -> tuple[str, ...]:
    registration = (policy.get("regional_project_indices", {}) or {}).get(project, {}) if policy else {}
    return tuple(util.distinct_ordered(value for value in (project, *registration.get("aliases", ())) if value))


def project_mentioned(text: str, names: tuple[str, ...]) -> bool:
    key = util.norm_for_match(text).casefold()
    return any(util.norm_for_match(name).casefold() in key for name in names if name)


def authority_catalog_item(policy, topic: str, project: str, unit: str, scholar: str):
    """Registered jurisdiction-wide documents are leads until the same project is found in the original."""
    if not project or not policy:
        return None
    registration = (policy.get("regional_project_indices", {}) or {}).get(project, {})
    authority = registration.get(f"{topic}_authority", "")
    catalog = ((policy.get("regional_authority_documents", {}) or {}).get(authority) or {}).get(topic, {})
    url = catalog.get("url", "")
    if not regional_publisher(url, policy):
        return None
    return build_item(title=catalog["title"], url=url, source_id="S43", publisher=util.domain_of(url),
                      access_level=AccessLevel.METADATA, doc_type=DocType.PROJECT_RECORD,
                      identifiers={"discovery_route": "regional_q05", "evidence_topic": f"regional_{topic}",
                                   "regional_names": region_names(policy, project), "regional_project": project,
                                   "regional_scholar": scholar, "regional_unit": unit})


class _NoticeLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.pending = None
        self.links: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            attrs = dict(attrs)
            self.pending = (attrs.get("href") or "", attrs.get("title") or "", [])

    def handle_data(self, data):
        if self.pending:
            self.pending[2].append(data.strip())

    def handle_endtag(self, tag):
        if tag != "a" or not self.pending:
            return
        href, label, parts = self.pending
        self.pending = None
        excerpt = " ".join(part for part in parts if part)
        label = label or " ".join(part for part in parts if len(part) > 5)[:120]
        if href and label:
            self.links.append((href, label, excerpt))


class RegionalProjectsConnector(BochaSearchConnector):
    def __init__(self, *, provider, transport=None):
        super().__init__(source_ids=("S43",), provider=provider)
        self.connector_type = "regional_projects"
        self.transport = transport or urllib_transport

    def _domain_for(self, request, source_id):
        return request.filters.get("regional_domain", "")

    @classmethod
    def _relevance_score(cls, hit, request, source_id=""):
        topic = request.filters["regional_topic"]
        excerpt = f"{hit.title} {hit.snippet}"
        names = request.filters["regional_names"]
        scholar, unit = cls._target_context(request)
        matched = project_mentioned(excerpt, names) if names else (
            bool(scholar and unit and project_mentioned(excerpt, (scholar,)) and project_mentioned(excerpt, (unit,))))
        if request.filters.get("academic_regional_grant_discovery") and not names:
            if not util.domain_of(hit.url).endswith(".gov.cn"):
                return None
            notice = _REGIONAL_GRANT_NOTICES[topic].search(hit.title)
            if matched and (notice or re.search(TOPICS[topic][0], excerpt)):
                return 10 if notice else 7
            area = request.filters.get("regional_area")
            issuer = f"{hit.title} {hit.site}"
            if (area and notice and area in issuer and _REGIONAL_ISSUER.search(issuer)
                    and _REGIONAL_GRANT_LIST.search(hit.title)):
                return 4
            return None
        if not matched or not re.search(TOPICS[topic][0], excerpt):
            return None
        if topic == "procurement" and not _EQUIPMENT.search(excerpt):
            return None
        score = 4 * bool(re.search(TOPICS[topic][0], hit.title))
        score += 3 * project_mentioned(hit.title, names)
        if topic == "approval":
            score += 4 * bool(re.search(r"重点项目名单|正式立项|立项结果|项目实施有关工作", hit.title))
        if topic == "funding":
            score += 3 * bool(re.search(r"资金下达|预算报告|预算草案|部门预算|资金分配", hit.title))
        return score + 1

    @staticmethod
    def _doc_type(hit, source_id):
        return DocType.PROJECT_RECORD

    def search(self, request, ctx):
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        project = project_hint(request.filters.get("regional_project"))
        scholar, unit = self._target_context(request)
        names = region_names(ctx.policy, project)
        grant_discovery = (request.card_id == "Q05" and request.track == "academic" and not project
                           and bool(request.filters.get("academic_regional_grant_discovery")))
        seeds = f'"{project}"' if project else f'"{unit}" "{scholar}"'
        place = _NATIONAL_RESEARCH_BODY.sub("", unit) if grant_discovery else unit
        region = _AREA.match(place)
        region_name = region[0] if region else ""
        sid = (request.sources or self.source_ids)[0]
        if grant_discovery and not (unit and scholar):
            return make_result(self.name, ObsStatus.BLOCKED, request=request.to_dict(),
                               per_source={sid: source_status(sid, ObsStatus.BLOCKED, count=0)},
                               stop_reason="P_DEPENDENCY_UNMET", request_count=0)
        registered = (ctx.policy.get("regional_project_indices", {}) or {}).get(project, {}) if ctx.policy else {}
        results = []
        steps = {}
        topic_queries = (_REGIONAL_GRANT_QUERIES if grant_discovery else
                         {name: terms for name, (_, terms) in TOPICS.items()})
        for topic, terms in topic_queries.items():
            if results and ctx.reserve_request is not None and not ctx.reserve_request():
                break
            area = region_name if topic in {"approval", "funding"} else ""
            query = " ".join(part for part in (seeds, area, terms) if part)
            index = registered.get("procurement_index") if topic == "procurement" else ""
            catalog = authority_catalog_item(ctx.policy, topic, project, unit, scholar)
            if catalog:
                result = make_result(self.name, ObsStatus.OK, request_count=0, items=[catalog])
                route = {"provider": "authority_catalog", "url": catalog.url, "query": project}
            elif index and regional_publisher(index, ctx.policy):
                result = self._procurement_index(index, ctx, sid)
                route = {"provider": "publisher_index", "url": index}
            else:
                domain = registered.get(f"{topic}_domain", "")
                result = super().search(replace(request, query=query, max_results=min(15, request.max_results),
                    filters={**request.filters, "regional_topic": topic, "regional_names": names,
                             "academic_regional_grant_discovery": grant_discovery, "regional_area": region_name,
                             "regional_domain": domain}), ctx)
                route = {"provider": self.provider.name, "query": query, "domain": domain}
            result.items = [item for item in result.items if regional_publisher(item.url, ctx.policy)][:3]
            for item in result.items:
                item.doc_type = DocType.PROCUREMENT_NOTICE if topic == "procurement" else DocType.PROJECT_RECORD
                item.identifiers.update(discovery_route="regional_q05_navigation" if grant_discovery else "regional_q05",
                                        evidence_topic=f"regional_{topic}",
                                        regional_names=names if grant_discovery else names or (unit,), regional_project=project,
                                        regional_scholar=scholar, regional_unit=unit)
            if result.status in (ObsStatus.OK, ObsStatus.EMPTY):
                result.status = ObsStatus.OK if result.items else ObsStatus.EMPTY
            results.append(result)
            steps[topic] = {**route, "status": result.status.value, "count": len(result.items), "error": result.error}
            if grant_discovery and result.stop_reason in SEARCH_ACCESS_STOPS:
                break
        payload = {**request.to_dict(), "discovery_routes": {sid: {"provider": "regional_projects", "steps": steps}}}
        merged = aggregate_results(self.name, results, request=payload)
        # A matching window and a commitment of funds cost more to miss than extra notices for one topic.
        merged.items = merged.items[:request.max_results]
        merged.per_source[sid] = source_status(sid, merged.status, count=len(merged.items), error=merged.error)
        merged.retry_allowed = False
        return merged

    def _procurement_index(self, url, ctx, sid):
        host = util.domain_of(url)
        allowed = lambda candidate: util.domain_of(candidate) == host and regional_publisher(candidate, ctx.policy)
        try:
            result = self.transport(HttpRequest(url=url, headers=html_headers(), timeout=12, redirect_allowed=allowed))
            html = decode_body(result.body, result.content_type)
            if result.status != 200 or not allowed(result.url or url) or looks_like_challenge(html[:1500]):
                raise ValueError("采购列表无法核对")
        except (OSError, TransportError, ValueError) as error:
            return make_result(self.name, ObsStatus.DEGRADED, error=str(error), request_count=1)
        parser = _NoticeLinks()
        parser.feed(html)
        items = []
        seen = set()
        for href, title, excerpt in parser.links:
            link = urljoin(result.url or url, href)
            if (not allowed(link) or link == url or link in seen or not re.search(TOPICS["procurement"][0], title)
                    or not _EQUIPMENT.search(title)):
                continue
            seen.add(link)
            day = re.search(r"\b(\d{1,2})\s+(20\d\d)-(\d\d)\b", excerpt)
            published = util.iso_date(f"{day[2]}-{day[3]}-{int(day[1]):02d}") if day else None
            items.append(build_item(title=title, url=link, source_id=sid, publisher=host,
                                    doc_type=DocType.PROCUREMENT_NOTICE, access_level=AccessLevel.METADATA,
                                    publish_date=published, identifiers={"publication_stage": "result" if _CLOSED.search(title) else "notice"}))
        return make_result(self.name, ObsStatus.OK if items else ObsStatus.EMPTY, items=items, request_count=1)

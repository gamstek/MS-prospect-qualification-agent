"""Find public lab operating material without assigning a service to a project."""

from __future__ import annotations

import re
from dataclasses import replace
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ... import util
from ...domain import DocType, ObsStatus
from ..base import aggregate_results, combine_status, source_status
from ..web_search import SEARCH_ACCESS_STOPS
from ..html_body import VOID_TAGS
from .bocha import BochaSearchConnector


_OPERATION = re.compile(
    r"送样|接样|样品(?:接收|登记|制备|流转|管理|编号)|排期|预约|检测流程|测试流程|试验流程|运行记录|"
    r"停机|计量校准|校验|仪器(?:设备)?(?:状态|管理|配置|使用|维修|投入运行)|设备(?:购置|验收|维保)|"
    r"分析检测|质检|化验|力学测试|检测(?:仪器|系统|设备)|实验装置|专业实验室|在线监测|试运行|"
    r"仪器排队|样品积压|批次放行|质检复测|实验数据.{0,8}(?:导出|回填|接口)|\bLIMS\b|\bELN\b|"
    r"sample (?:submission|intake|preparation)|instrument (?:availability|maintenance)|turnaround",
    re.I,
)
_LINK_LABEL = re.compile(r"送样单|委托单|(?:送样|接样|检测|测试|试验|实验|预约|样品流转|仪器使用)流程|"
                         r"操作规程|使用手册|运行记录|状态登记|样品(?:要求|管理)|仪器(?:清单|状态)|测试须知|"
                         r"竣工验收报告|验收监测报告|校准证书|检定证书|试运行报告|排污许可执行报告|"
                         r"设备采购清单|设备购置预算|设备费明细|采购需求|设备技术参数")
_LINK_EXT = re.compile(r"\.(?:pdf|docx|doc|xlsx|xls|html?|aspx|jsp|psp)$", re.I)
_FILE_EXT = re.compile(r"\.(?:pdf|docx?|xlsx?)$", re.I)
_MENU_CLASSES = frozenset({"nav", "nav-wrap", "navm-box", "nav-menu", "menu", "breadcrumb", "breadcrumbs", "footer"})
_ACADEMIC_TOPICS = {
    "shared_instrument": (re.compile(r"共享|预约|送样|测试须知|仪器清单|开放仪器|停机|机时|周转"),
                          "课题组 共享仪器 预约 送样"),
    "equipment_budget": (re.compile(r"设备费|仪器预算|设备预算|采购预算|专项预算|预算明细|专项经费|购置费|资金安排"),
                         "科研项目 设备费 专项预算 购置费"),
    "equipment_procurement": (re.compile(r"采购|招标|中标|成交|合同|询价"),
                              "仪器设备 采购意向 招标 成交合同"),
}
_INSTRUMENT = re.compile(r"仪器|设备|试验机|实验装置|在线监测|表征平台|分析测试")


def official_lab_url(url: str, policy) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if policy is None or parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return False
    return (policy.domain_allowed(url) and (util.official_cn_domain_rank(url) < 3
            or util.domain_of(url) in (policy.get("first_party_publishers", ()) or ())))


class LabOperationsConnector(BochaSearchConnector):
    """Discover public originals for one named scholar/institution or execution unit."""

    def __init__(self, source_ids=("S40",), *, provider):
        super().__init__(source_ids=source_ids, provider=provider)
        self.connector_type = "lab_operations"

    def _domain_for(self, request, source_id):
        return str(request.filters.get("verified_lab_domain") or "")

    @classmethod
    def _relevance_score(cls, hit, request, source_id=""):
        excerpt = f"{hit.title} {hit.snippet}"
        topic = str(request.filters.get("academic_evidence_topic") or "")
        if topic in _ACADEMIC_TOPICS:
            detector, _ = _ACADEMIC_TOPICS[topic]
            if not detector.search(excerpt) or (topic == "equipment_procurement" and not _INSTRUMENT.search(excerpt)):
                return None
            if topic == "equipment_budget" and (reference := request.filters.get("verified_grant_reference")):
                return 12 if util.citations_match_project_ref((excerpt,), reference) else None
            _, unit = cls._target_context(request)
            normalized = util.norm_for_match(excerpt)
            person = any(util.norm_for_match(name) in normalized for name in cls._target_names(request))
            unit_match = bool(unit and util.norm_for_match(unit) in normalized)
            if not person and not unit_match:
                return None
            return 7 * person + 3 * unit_match + 2 * bool(detector.search(hit.title))
        project = str(request.opportunity.get("title") or "")
        project_hit = bool(request.track == "industry" and request.filters.get("lab_exact_project")
                           and len(project) >= 8 and util.norm_for_match(project) in util.norm_for_match(excerpt))
        focused_operation = (request.filters.get("verified_experiment_probe")
                             and re.search(r"交样|上机|出样|复测|报告出具|数据回传|附件|附表", excerpt))
        if (not (_OPERATION.search(excerpt) or focused_operation)
                and not (project_hit and re.search(r"环境影响|环评|竣工验收", excerpt))):
            return None
        name, unit = cls._target_context(request)
        if request.track == "industry":
            unit = request.opportunity.get("execution_unit") or unit
        normalized = util.norm_for_match(excerpt)
        person = bool(name and util.norm_for_match(name) in normalized)
        unit_match = bool(unit and util.norm_for_match(unit) in normalized)
        if (request.track == "industry" and not unit_match and not project_hit) or not (person or unit_match or project_hit):
            return None
        return 6 * project_hit + 5 * person + 3 * unit_match + 2 * bool(_OPERATION.search(hit.title))

    @staticmethod
    def _doc_type(hit, source_id):
        return DocType.FACILITY_NOTICE

    def search(self, request, ctx):
        name, unit = self._target_context(request)
        if request.track == "academic" and request.card_id == "Q04" and name and unit:
            if request.filters.get("verified_evidence_followup"):
                # The upstream paper supplies the instrument/method. Keep that
                # query and run only the requested facet instead of expanding it.
                return self._academic_evidence(request, ctx, name, unit, exact=True)
            return self._academic_evidence(request, ctx, name, unit)
        if request.card_id and request.card_id != "Q04":
            query = request.query
        elif request.track == "industry":
            site = request.opportunity.get("execution_unit") or name
            query = f'"{site}" 检测 化验室 检测设备'
        else:
            query = f'{name} {unit} 实验室 仪器设备 送样 测试 设备购置'
        per_source = replace(request, query=query, max_results=min(request.max_results, 10))
        result = super().search(per_source, ctx)
        selected = [item for item in result.items if official_lab_url(item.url, ctx.policy)]
        fallback = None
        if (request.track == "academic" and unit and name
                and not request.filters.get("verified_experiment_probe")):
            fallback = replace(per_source, query=f'"{unit}" 分析测试中心 样品送样 仪器 运行')
        elif request.opportunity.get("opportunity_type") == "site_research":
            project = str(request.opportunity.get("title") or "")
            if len(project) >= 8 and re.search(r"平台|工程|项目|产线|生产线", project):
                fallback = replace(per_source, query=f'"{project}" 环境影响 竣工验收 在线监测',
                                   filters={**request.filters, "verified_lab_domain": "", "lab_exact_project": True})
        if (not selected and result.status is ObsStatus.EMPTY and fallback is not None
                and (ctx.reserve_request is None or ctx.reserve_request())):
            result = super().search(fallback, ctx)
            result.request_count += 1
            selected = [item for item in result.items if official_lab_url(item.url, ctx.policy)]
        if result.status not in (ObsStatus.OK, ObsStatus.EMPTY):
            return result
        result.items = selected
        sid = (request.sources or self.source_ids)[0]
        for item in selected:
            item.identifiers["discovery_route"] = "lab_operations"
        result.status = ObsStatus.OK if selected else ObsStatus.EMPTY
        result.per_source[sid] = source_status(sid, result.status, count=len(selected),
                                               error="未见获准的官方原件" if not selected else None)
        return result

    def _academic_evidence(self, request, ctx, name: str, unit: str, *, exact: bool = False):
        sid = (request.sources or self.source_ids)[0]
        results = []
        steps = {}
        for topic, (_, terms) in _ACADEMIC_TOPICS.items():
            if exact and topic != request.filters.get("academic_evidence_topic"):
                continue
            if results and ctx.reserve_request is not None and not ctx.reserve_request():
                break
            query = request.query if exact else f'"{unit}" {name} {terms}'
            result = super().search(replace(request, query=query, max_results=min(request.max_results, 8),
                filters={**request.filters, "academic_evidence_topic": topic}), ctx)
            reference = request.filters.get("verified_grant_reference") if exact and topic == "equipment_budget" else ""
            eligible = [item for item in result.items if official_lab_url(item.url, ctx.policy)][:3]
            for item in eligible:
                item.identifiers.update(discovery_route="lab_operations", evidence_topic=topic,
                    candidate_scope=("named_group_lead" if any(
                        util.norm_for_match(alias) in util.norm_for_match(f"{item.title} {item.snippet}")
                        for alias in self._target_names(request)) else "institution_lead"))
                if reference:
                    item.identifiers["grant_reference"] = reference
            result.items = eligible
            if result.status in {ObsStatus.OK, ObsStatus.EMPTY}:
                result.status = ObsStatus.OK if eligible else ObsStatus.EMPTY
            results.append(result)
            steps[topic] = {**result.request.get("discovery_routes", {}).get(sid, {}),
                            "status": result.status.value, "count": len(eligible), "error": result.error}
            if result.stop_reason in SEARCH_ACCESS_STOPS:
                break
        payload = request.to_dict()
        payload["discovery_routes"] = {sid: {"provider": self.provider.name, "steps": steps}}
        merged = aggregate_results(self.name, results, request=payload)
        merged.items = merged.items[:request.max_results]
        merged.status = combine_status(steps, item_count=len(merged.items))
        merged.per_source[sid] = source_status(sid, merged.status, count=len(merged.items), error=merged.error)
        merged.retry_allowed = False
        return merged


class _PublicLabLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.href = ""
        self.text = []
        self.links = []
        self.navigation: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in VOID_TAGS:
            return
        fields = dict(attrs)
        if (self.navigation or tag in {"nav", "footer", "aside", "template"}
                or (fields.get("role") or "").lower() in {"navigation", "contentinfo"}
                or "hidden" in fields or (fields.get("aria-hidden") or "").lower() == "true"
                or _MENU_CLASSES.intersection((fields.get("class") or "").lower().split())):
            self.navigation.append(tag)
            return
        if tag == "a":
            self.href = fields.get("href") or ""
            self.text = []

    def handle_data(self, data):
        if self.href and not self.navigation:
            self.text.append(data)

    def handle_endtag(self, tag):
        if self.navigation:
            for i in range(len(self.navigation) - 1, -1, -1):
                if self.navigation[i] == tag:
                    del self.navigation[i:]
                    break
            return
        if tag == "a" and self.href:
            self.links.append((self.href, util.norm_text("".join(self.text))))
            self.href = ""


def public_lab_links(html: str, parent_url: str, policy, *, allow_generic_file: bool = False) -> list[dict[str, str]]:
    parser = _PublicLabLinks()
    parser.feed(html)
    parser.close()
    output = {}
    generic = None
    parent_host = urlsplit(parent_url).hostname
    for href, title in parser.links:
        url = urljoin(parent_url, href)
        parts = urlsplit(url)
        if (url == parent_url or parts.hostname != parent_host or parts.fragment
                or not _LINK_EXT.search(parts.path) or not official_lab_url(url, policy)):
            continue
        is_file = bool(_FILE_EXT.search(parts.path))
        if not (_LINK_LABEL.search(title) or (is_file and "流程" in title)):
            if (allow_generic_file and is_file and generic is None
                    and re.fullmatch(r"(?:附件|附表)(?:\s*[一二三四五六七八九十0-9]+)?", title)):
                generic = {"url": url, "title": title, "expected_type": DocType.FACILITY_NOTICE.value}
            continue
        if not is_file and title in {"测试须知", "仪器清单"}:
            continue
        output.setdefault(url, {"url": url, "title": title[:150], "expected_type": DocType.FACILITY_NOTICE.value})
        if len(output) == 5:
            break
    if generic and len(output) < 5:
        output.setdefault(generic["url"], generic)
    return list(output.values())

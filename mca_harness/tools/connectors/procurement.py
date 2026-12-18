"""Read-only search of a procurement publisher's public notice listing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..reader import decode_body, looks_like_challenge
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, SearchRequest, ToolResult,
    TransportError, build_item, classify_http_status, html_headers, make_result,
    source_status, urllib_transport,
)

SEARCH_URL = "https://gdzbcg.com.cn/list.php"
PUBLISHER = "广东招标采购网"
CHENGEZHAO_INDEX = "https://www.chengezhao.com/cms/search.json"
_CHENGEZHAO_POST = re.compile(r"/cms/post/[0-9a-f]/[0-9a-f]/[0-9a-f]{5,32}/")
_NOTICE_LINK = re.compile(r"/?display\.php\?id=\d+")
_NOTICE_TERMS = re.compile(r"采购|招标|中标|成交|更正|澄清|延期|终止|废标|验收")
_RELEVANT_EQUIPMENT = re.compile(
    r"分析仪|光谱|色谱|仪器仪表|实验|化验|质检|检测设备|检测仪|自动化|AGV|数据平台|"
    r"采样|检测系统|数字化|信息中心|生产执行系统", re.I)
_NEW_PURCHASE = re.compile(r"招标公告|采购公告|询价公告|询比采购|需求征集|采购意向")
_COMPANY_SUFFIX = re.compile(r"股份有限公司$|有限责任公司$|有限公司$")
_SECTOR_SUFFIX = re.compile(r"(?:有色金属|新材料|矿业|科技|工业|集团)$")
_NOTICE_SUFFIX = re.compile(
    r"(?:公开招标公告|招标公告|采购公告|询价公告|中标候选人公示|成交候选人公示|"
    r"中标结果公示|中标结果公告|成交结果公告|中标公告|成交公告|"
    r"更正公告|招标答疑纪要|澄清公告|终止公告|结果公告)[。\s]*$")
_OUTCOME = re.compile(r"中标|成交|终止|废标")
_BUYER_NAME = re.compile(r"(?:招标人|采购人)[)）]?(?:名称)?(?:\s*(?:为|[:：])\s*|[ \t]*\r?\n[ \t]*)"
                         r"([^\n，。；,;]{4,85})")
_BUYER_SECTION = re.compile(r"(?:招标人|采购人)信息[^\S\n]*[:：]?[^\S\n]*\n[ \t]*名[ \t]*称[ \t]*[:：][ \t]*"
                            r"([^\n，。；,;]{4,85})")
_BUYER_CONTRACT = re.compile(r"采购人\s*[(（]甲方[)）][ \t]*[:：][ \t]*([^\n，。；,;]{4,85})")
_INSTITUTION_PROJECT = re.compile(
    r"(?<!代理)(?:项目编号|采购编号|招标编号)[ \t]*[:：][ \t\n]*"
    r"([A-Za-z0-9][A-Za-z0-9_.()/-]{2,69}|[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z()_/-]{0,35}"
    r"\d[A-Za-z0-9_./-]{2,32}(?:号)?)", re.I)
_INSTITUTION_PROJECT_TITLE = re.compile(r"(?:项目名称|项目标题)[ \t]*[:：][ \t]*([^\n。；;]{4,120})")
_INSTITUTION_LOT = re.compile(
    r"(?:标段编号|标包编号|分包编号|合同包号|包编号|标包号|包号)[ \t]*[:：][ \t\n]*(?:第|包)?"
    r"([A-Za-z0-9][A-Za-z0-9_.()/-]{0,69})(?![A-Za-z0-9])", re.I)
_PROCUREMENT_CODE = re.compile(r"(?<![A-Za-z0-9_/-])[0-9]{10,}[A-Z]{2,}[0-9]{3,}(?![A-Za-z0-9_/-])", re.I)
_PROCUREMENT_LIFECYCLE = re.compile(
    r"采购|招标|中标|成交|更正|变更|澄清|延期|终止|废标|合同|履约|交付|验收|计量|校准|运行台账")


def _target_names(request: SearchRequest) -> list[str]:
    entity = request.entity
    opportunity = request.opportunity
    if opportunity.get("opportunity_type") == "site_research":
        return util.distinct_ordered(str(name) for name in (
            opportunity.get("buyer"), opportunity.get("execution_unit"),
            *(opportunity.get("unit_aliases") or ()),
        ) if name and len(str(name)) >= 3)
    names = [str(opportunity.get("buyer") or ""),
             str(entity.get("canonical_name") or ""),
             *[str(name) for name in entity.get("aliases", ()) if name]]
    for name in tuple(names):
        stem = _COMPANY_SUFFIX.sub("", name)
        if stem == name:
            continue
        stem = re.sub(r"^[\u4e00-\u9fff]{2,8}?市", "", stem)
        normalized = _SECTOR_SUFFIX.sub("", stem)
        names.append(normalized if len(normalized) >= 4 else stem)
    return util.distinct_ordered(name.strip() for name in names if len(name.strip()) >= 4)


@dataclass(frozen=True)
class ProcurementNoticeAnchor:
    buyer: str
    project_ref: str
    title: str
    publish_date: str = ""
    lot_ref: str = ""
    publisher_host: str = ""
    project_quote: str = ""
    buyer_quote: str = ""
    lot_quote: str = ""
    campus_roots: tuple[str, ...] = ()
    project_title: str = ""


def _notice_title(title: str) -> str:
    title = re.sub(r"^\[业务公告/[^\]]+\]\s*", "", title)
    return re.split(r"_广东招标采购网|\s+-\s+诚E招电子采购交易平台", title, maxsplit=1)[0].strip()


def _procurement_buyers(text: str) -> list[str]:
    return util.distinct_ordered(
        match.strip(" )）") for match in _BUYER_NAME.findall(text)
        if re.search(r"(?:公司|大学|学院|研究院|研究所|中心|厂|矿|医院)\s*$", match))


def procurement_buyer_ref(text: str) -> tuple[str, str] | None:
    buyers = _procurement_buyers(text)
    refs = util.procurement_project_refs(text)
    return (buyers[0], refs[0]) if len(buyers) == 1 and len(refs) == 1 else None


def procurement_attachment_binding(document, text: str, *, documents, text_for) -> tuple[str, str, str] | None:
    """Use a same-transaction original only when its own attachment notice has no buyer field."""
    if document.source_id == "S42":
        from .cnbm_procurement import portal_notice_code

        ids = document.identifiers or {}
        buyer, ref = ids.get("buyer"), ids.get("project_ref")
        lines = text.splitlines()
        if (buyer and ref and buyer == ids.get("verified_project_subject")
                and portal_notice_code(document.url) == ids.get("notice_id")
                and f"采购人：{buyer}" in lines
                and any(line in lines for line in (f"标段编号：{ref}", f"项目编号：{ref}"))):
            return buyer, ref, document.document_id
        return None
    direct = procurement_buyer_ref(text)
    if direct:
        return (*direct, document.document_id)
    target = util.guangdong_trade_notice_url(document.url)
    refs = util.procurement_project_refs(text)
    if (document.source_id != "S37" or not target or _procurement_buyers(text)
            or refs != [target["projectCode"]]):
        return None
    candidates = {}
    for sibling in documents:
        if (sibling.document_id == document.document_id or sibling.run_id != document.run_id
                or sibling.source_id != document.source_id or not sibling.publish_date
                or sibling.doc_type is not DocType.PROCUREMENT_NOTICE
                or sibling.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                or (sibling.identifiers or {}).get("procurement_attachment")):
            continue
        origin = util.guangdong_trade_notice_url(sibling.url)
        if not origin or any(origin[key] != target[key] for key in ("siteCode", "projectCode")):
            continue
        buyer_ref = procurement_buyer_ref(text_for(sibling.document_id) or "")
        if buyer_ref and buyer_ref[1] == target["projectCode"]:
            buyer = util.norm_for_match(buyer_ref[0]).casefold()
            candidates.setdefault(buyer, (*buyer_ref, sibling.document_id))
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def notice_anchor(document, text: str, *, entity, opportunity) -> ProcurementNoticeAnchor | None:
    """Return exactly one buyer/ref pair present in a dated publisher original."""
    if (util.domain_of(document.url) not in {"gdzbcg.com.cn", "chengezhao.com", "ygp.gdzwfw.gov.cn"}
            or document.doc_type != DocType.PROCUREMENT_NOTICE or not document.publish_date
            or (getattr(document, "identifiers", None) or {}).get("procurement_attachment")):
        return None
    title = _notice_title(document.title)
    request = SearchRequest(query="", entity=entity.to_dict(),
                            opportunity=opportunity.to_dict())
    names = [util.norm_for_match(name) for name in _target_names(request)]
    binding = procurement_buyer_ref(text)
    if binding is None:
        return None
    buyer, project_ref = binding
    if not any(name in util.norm_for_match(title) or name in util.norm_for_match(buyer) for name in names):
        return None
    return ProcurementNoticeAnchor(buyer, project_ref, title, document.publish_date)


def institution_procurement_anchor(document, text: str, *, entity, opportunity,
                                   config, verified_campuses=()) -> ProcurementNoticeAnchor | None:
    """Link a dated official original to its institutional buyer for discovery."""
    from .academic_portal import campus_root, institution_labels, publisher_matches
    from .institution_directory import InstitutionDirectoryConnector

    if (str(getattr(opportunity, "track", "")) != "academic" or not document.publish_date
            or not config or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or (document.identifiers or {}).get("procurement_attachment")
            or not (document.doc_type == DocType.PROCUREMENT_NOTICE
                    or _PROCUREMENT_LIFECYCLE.search(document.title))):
        return None
    directory = config.sources.get("S33")
    unit = getattr(entity, "primary_unit", "") or getattr(opportunity, "execution_unit", "")
    settings = InstitutionDirectoryConnector._directory_settings(directory.supports, unit) if directory else {}
    institutional_names = {util.norm_for_match(str(name))
                           for name in (*settings.get("units", ()), *institution_labels(unit)) if name}
    campus_roots = set(verified_campuses)
    for key in ("faculty", "projects", "procurement"):
        host = util.domain_of(settings.get(key, ""))
        if host.endswith((".edu.cn", ".ac.cn")):
            campus_roots.add(".".join(host.split(".")[-3:]))
    if (root := campus_root(document.url, config.policy)) and publisher_matches(
            unit, document.title, text, document.publisher):
        campus_roots.add(root)
    publisher_host = util.domain_of(document.url)
    if not _official_institution_notice(document.url, campus_roots, config.policy):
        return None
    fields = _institution_notice_fields(text)
    if fields is None or util.norm_for_match(fields[0]) not in institutional_names:
        return None
    buyer, project_ref, lot_ref, project_quote, buyer_quote, lot_quote = fields
    project_titles = {value.strip() for value in _INSTITUTION_PROJECT_TITLE.findall(text)}
    project_title = next(iter(project_titles)) if len(project_titles) == 1 else ""
    return ProcurementNoticeAnchor(buyer, project_ref, _notice_title(document.title), document.publish_date,
                                   lot_ref, publisher_host, project_quote, buyer_quote, lot_quote,
                                   tuple(sorted(campus_roots)), project_title)


def _institution_buyers(text: str) -> dict[str, tuple[str, str]]:
    buyers = {}
    for pattern in (_BUYER_SECTION, _BUYER_CONTRACT, _BUYER_NAME):
        for match in pattern.finditer(text):
            buyer = match[1].strip(" )）")
            if re.search(r"(?:大学|学院|研究院|研究所|中心|公司)\s*$", buyer):
                buyers.setdefault(util.norm_for_match(buyer), (buyer, match[0]))
    return buyers


def _institution_notice_fields(text: str) -> tuple[str, str, str, str, str, str] | None:
    buyers = _institution_buyers(text)
    if len(buyers) != 1:
        return None
    buyer, buyer_quote = next(iter(buyers.values()))
    projects = {match[1].casefold(): (match[1], match[0]) for match in _INSTITUTION_PROJECT.finditer(text)
                if any(char.isdigit() for char in match[1])}
    lots = {match[1].casefold(): (match[1], match[0]) for match in _INSTITUTION_LOT.finditer(text)}
    if len(projects) != 1 or len(lots) > 1:
        return None
    project_ref, project_quote = next(iter(projects.values()))
    lot_ref, lot_quote = next(iter(lots.values()), ("", ""))
    return buyer, project_ref, lot_ref, project_quote, buyer_quote, lot_quote


def labelled_lot_refs(text: str) -> set[str]:
    return {match[1].casefold() for match in _INSTITUTION_LOT.finditer(util.nfkc(text))}


def _official_institution_notice(url: str, campus_roots, policy) -> bool:
    host = util.domain_of(url)
    return bool(host and policy is not None and policy.domain_allowed(url) and (
        any(host == root or host.endswith(f".{root}") for root in campus_roots)
        or host.endswith(".gov.cn")))


def institution_procurement_candidate(url: str, title: str, snippet: str,
                                       scope: dict, policy) -> tuple[int, str]:
    """Reject explicit mismatches; reserve weaker snippets for the original check."""
    origin = scope["publisher_host"]
    if not _official_institution_notice(url, scope["campus_roots"], policy):
        return 0, "procurement_publisher_not_official"
    text = util.nfkc(f"{title}\n{snippet}")
    expected = scope["project_ref"].casefold()
    refs = {match[1].casefold() for match in _INSTITUTION_PROJECT.finditer(text)}
    refs.update(ref.casefold() for ref in _PROCUREMENT_CODE.findall(text))
    if refs - {expected}:
        return 0, "procurement_project_ref_mismatch"
    buyer_name = util.norm_for_match(scope["buyer"])
    if _institution_buyers(text).keys() - {buyer_name}:
        return 0, "procurement_buyer_mismatch"
    if lot_ref := scope.get("lot_ref"):
        lots = {match[1].casefold() for match in _INSTITUTION_LOT.finditer(text)}
        if lots - {lot_ref.casefold()}:
            return 0, "procurement_lot_ref_mismatch"
    if util.citations_match_project_ref((text,), scope["project_ref"]):
        return 12, ""
    normalized = util.norm_for_match(text)
    project_title = util.norm_for_match(scope.get("project_title") or "")
    if (buyer_name in normalized and _PROCUREMENT_LIFECYCLE.search(text) and util.domain_of(url) == origin
            and (not project_title or project_title in normalized)):
        return 4, ""
    return 0, "procurement_project_ref_unconfirmed"


def institution_procurement_read_binding(document, text: str, scope: dict, policy) -> dict:
    """Read-side binding must find the same labeled values in the new original."""
    if (document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or not _official_institution_notice(document.url, scope["campus_roots"], policy)):
        return {}
    fields = _institution_notice_fields(text)
    if fields is None:
        return {}
    buyer, project_ref, lot_ref, project_quote, buyer_quote, lot_quote = fields
    if (util.norm_for_match(buyer) != util.norm_for_match(scope["buyer"])
            or project_ref.casefold() != scope["project_ref"].casefold()
            or (scope["lot_ref"] and lot_ref.casefold() != scope["lot_ref"].casefold())):
        return {}
    return {**scope, "lot_ref": lot_ref, "project_quote": project_quote,
            "buyer_quote": buyer_quote, "lot_quote": lot_quote}


class _NoticeLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.href = ""
        self.label: list[str] = []
        self.title = ""

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        attributes = dict(attrs)
        href = attributes.get("href") or ""
        self.href = href if _NOTICE_LINK.fullmatch(href) else ""
        self.title = attributes.get("title") or ""
        self.label = []

    def handle_data(self, data):
        if self.href:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            # “正在报名”是列表展示状态，不能证明公告仍有效。
            title = util.norm_text(self.title or " ".join(self.label))
            title = re.sub(r"\s*(?:正在报名|报名已截止)\s*$", "", title)
            self.links.append((self.href, title))
            self.href = ""


class ProcurementPublisherConnector(BaseConnector):
    """A bounded GET to the publisher's own public search form."""

    name = "search_records"
    connector_type = "procurement_publisher"

    def __init__(self, source_ids=("S34",), *, transport=None, timeout: float = 10.0) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = timeout

    def capability(self) -> dict:
        return {
            "tool": self.name, "connector": self.connector_type,
            "source_ids": list(self.source_ids), "automated": True,
            "access_level": AccessLevel.METADATA.value,
            "supports": {"entities": ["buyer", "opportunity"], "filters": ["project_ref"],
                         "fields": ["title", "url"], "per_source_limit": 10},
            "note": "招标发布方公开站内检索；命中链接须回到原公告/可读附件核验。",
        }

    def supports_search(self, request: SearchRequest) -> bool:
        if not ((request.card_id == "Q15"
                 or (request.card_id == "Q14" and request.track == "industry"))
                and bool(_target_names(request))):
            return False
        if request.sources == ("S34",):
            return True
        scope = " ".join(str(value or "") for value in (
            request.entity.get("canonical_name"), request.opportunity.get("buyer"),
            request.opportunity.get("execution_unit"), request.opportunity.get("site"),
            request.query, request.filters.get("procurement_notice_title"),
        ))
        return bool(re.search(
            r"广东|广州|深圳|珠海|汕头|佛山|韶关|湛江|肇庆|江门|茂名|惠州|梅州|汕尾|河源|阳江|清远|东莞|中山|潮州|揭阳|云浮|粤",
            scope,
        ))

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = (request.sources or self.source_ids)[0]
        names = _target_names(request)
        notice_title = request.filters.get("procurement_notice_title", "")
        base_title = _NOTICE_SUFFIX.sub("", notice_title) if isinstance(notice_title, str) else ""
        title_parts = re.split(r"[-—]{2,}|[:：]", base_title)
        if len(title_parts) > 1:
            prefix = title_parts[0].strip()
            for name in sorted(names, key=len, reverse=True):
                if prefix.startswith(name):
                    prefix = prefix.removeprefix(name).strip()
                    break
            qualified_title = prefix if len(prefix) >= 5 else title_parts[-1].strip()
            if len(qualified_title) >= 5:
                base_title = qualified_title
        search_term = (base_title or min(names, key=len)) if names else ""
        payload = request.to_dict()
        payload["discovery_routes"] = {
            source_id: {"provider": self.connector_type, "domain": "gdzbcg.com.cn",
                        "query": search_term}}

        def result(status: ObsStatus, *, error: str | None = None, items=(), request_count=1):
            return make_result(self.name, status, items=items, request=payload, error=error,
                               request_count=request_count, per_source={source_id: source_status(
                                   source_id, status, count=len(items), error=error,
                                   limited=status is ObsStatus.BLOCKED)})

        if not search_term:
            return result(ObsStatus.BLOCKED, error="采购发布方搜索缺少采购人", request_count=0)
        try:
            response = self.transport(HttpRequest(
                f"{SEARCH_URL}?{urlencode({'search': search_term})}",
                headers=html_headers(), timeout=self.timeout,
                redirect_allowed=lambda url: urlsplit(url).hostname == "gdzbcg.com.cn"))
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return result(status, error=f"招标发布方站内搜索 HTTP {response.status}")
            html = decode_body(response.body, response.content_type)
            if looks_like_challenge(html):
                return result(ObsStatus.BLOCKED, error="采购发布方返回访问验证")
            parser = _NoticeLinks()
            parser.feed(html)
            parser.close()
        except (OSError, ValueError, TransportError) as exc:
            return result(ObsStatus.DEGRADED, error=f"采购发布方查询失败：{type(exc).__name__}")
        if not parser.links and "list.php?search=" not in html:
            return result(ObsStatus.DEGRADED, error="采购发布方搜索页缺少可识别的列表结构")

        def relevant(title: str) -> bool:
            return bool(_NOTICE_TERMS.search(title) and
                        any(util.norm_for_match(name) in util.norm_for_match(title) for name in names))

        matches = {href: title for href, title in parser.links if relevant(title)}
        ordered = sorted(matches.items(), key=lambda item: (
            not bool(_RELEVANT_EQUIPMENT.search(item[1])),
            not bool(_NEW_PURCHASE.search(item[1])) if request.card_id == "Q14" else False,
        ))
        if request.card_id == "Q14" and ordered:
            # 在首条方向相关的公告后预留一则结果原件，兼顾发现和状态核实。
            outcome = next((entry for entry in ordered
                            if re.search(r"中标|成交|终止|废标", entry[1])), None)
            if outcome is not None and outcome != ordered[0]:
                ordered.remove(outcome)
                ordered.insert(1, outcome)
        items = [build_item(title=title, url=urljoin(SEARCH_URL, href), publisher=PUBLISHER,
                            source_id=source_id, source_family="gdzbcg.com.cn",
                            doc_type=DocType.PROCUREMENT_NOTICE, access_level=AccessLevel.METADATA,
                            rank=rank, identifiers={"provider": self.connector_type})
                 for rank, (href, title) in enumerate(ordered[:request.max_results], 1)]
        return result(ObsStatus.OK if items else ObsStatus.EMPTY, items=items)


class ChengezhaoProcurementConnector(ProcurementPublisherConnector):
    """Read-only adapter for the brochure site's public notice search index."""

    connector_type = "chengezhao_procurement"

    def __init__(self, source_ids=("S35",), *, transport=None, timeout: float = 10.0) -> None:
        super().__init__(source_ids, transport=transport, timeout=timeout)

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = (request.sources or self.source_ids)[0]
        payload = request.to_dict()
        payload["discovery_routes"] = {
            source_id: {"provider": self.connector_type, "domain": "chengezhao.com",
                        "url": CHENGEZHAO_INDEX}}

        def result(status: ObsStatus, *, error: str | None = None, items=(), request_count=1):
            return make_result(self.name, status, items=items, request=payload, error=error,
                               request_count=request_count, per_source={source_id: source_status(
                                   source_id, status, count=len(items), error=error,
                                   limited=status is ObsStatus.BLOCKED)})

        names = [util.norm_for_match(name) for name in _target_names(request)]
        original_title = str(request.filters.get("procurement_notice_title") or "")
        project_ref = util.norm_for_match(str(request.opportunity.get("project_ref") or ""))
        package = util.norm_for_match(_NOTICE_SUFFIX.sub("", original_title))
        followup = request.card_id == "Q15"
        if not names or (followup and not (package or project_ref)):
            return result(ObsStatus.BLOCKED, error="采购索引缺少核实对象", request_count=0)
        try:
            response = self.transport(HttpRequest(
                CHENGEZHAO_INDEX, headers=html_headers(), timeout=self.timeout,
                redirect_allowed=lambda url: (urlsplit(url).scheme == "https" and
                    urlsplit(url).hostname in {"www.chengezhao.com", "chengezhao.com"})))
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return result(status, error=f"招标发布方索引 HTTP {response.status}")
            rows = response.json()
            if not isinstance(rows, list):
                return result(ObsStatus.DEGRADED, error="招标发布方索引结构已变更")
        except (OSError, ValueError, TransportError) as exc:
            return result(ObsStatus.DEGRADED, error=f"招标发布方索引读取失败：{type(exc).__name__}")
        matches = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = util.norm_text(str(row.get("title") or ""))
            normalized = util.norm_for_match(title)
            if not (_NOTICE_TERMS.search(title) and any(name in normalized for name in names)):
                continue
            if followup and not (
                    (project_ref and project_ref in normalized) or
                    (package and package == util.norm_for_match(_NOTICE_SUFFIX.sub("", title)))):
                continue
            url = urljoin(CHENGEZHAO_INDEX, str(row.get("permalink") or ""))
            parts = urlsplit(url)
            if (parts.scheme == "https" and parts.netloc in {"chengezhao.com", "www.chengezhao.com"}
                    and _CHENGEZHAO_POST.fullmatch(parts.path)):
                matches[url] = title
        ordered = sorted(matches.items(), key=lambda item: (
            not bool(_OUTCOME.search(item[1])) if followup else not bool(_RELEVANT_EQUIPMENT.search(item[1])),
            not bool(_NEW_PURCHASE.search(item[1])),
        ))
        if ordered and not followup:
            first_package = util.norm_for_match(_NOTICE_SUFFIX.sub("", ordered[0][1]))
            same_package_result = next((item for item in ordered[1:] if _OUTCOME.search(item[1]) and
                util.norm_for_match(_NOTICE_SUFFIX.sub("", item[1])) == first_package), None)
            if same_package_result:
                ordered.remove(same_package_result)
                ordered.insert(1, same_package_result)
        items = [build_item(title=title, url=url, publisher="诚E招电子采购交易平台",
                            source_id=source_id, source_family="chengezhao.com",
                            doc_type=DocType.PROCUREMENT_NOTICE, access_level=AccessLevel.METADATA,
                            rank=rank, identifiers={"provider": self.connector_type})
                 for rank, (url, title) in enumerate(ordered[:request.max_results], 1)]
        return result(ObsStatus.OK if items else ObsStatus.EMPTY, items=items)

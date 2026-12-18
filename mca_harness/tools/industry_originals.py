"""Official issuer discovery routes, grounded in a previously read official disclosure."""

from __future__ import annotations

import re
from collections.abc import Iterable

from .. import util
from ..config import Policy
from ..domain import AccessLevel, DocType, DocumentVersion, ToolObservation
from .connectors.project_trace import project_publisher
from .securities_identity import SecuritiesAlias, securities_discovery_candidate

_DISCLOSURE_PUBLISHERS = {
    "static.cninfo.com.cn", "static.sse.com.cn", "disc.static.szse.cn", "disc.szse.cn",
}
_WEBSITE = re.compile(
    r"(?:^|[|\t])[ \t]*(?:公司(?:的)?(?:国际)?(?:互联网|官方)?网[址站]|互联网网址)"
    r"\s*[:|]?\s*(?:https?://)?([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?=[/|\s]|$)",
    re.IGNORECASE | re.MULTILINE,
)
_CENTRE = r"(?:检测|质检|检验|分析测试|测试分析|测试|质控)中心"
_FACILITY = re.compile(
    rf"试验线|试验平台|实验室|中试|研发|技术中心|研究院|工程研究中心|{_CENTRE}"
)
_PROFILE = re.compile(
    r"技术中心|研发(?:中心|平台|实力|能力|体系|创新)|研究院|工程研究中心|"
    rf"{_CENTRE}|实验室|科研平台"
)
_OTHER_UNIT = re.compile(r"子公司|分公司|孙公司|控股公司|参股公司|基地")
_ROUTES = {
    "environmental_trial": ("Q08", "S29", "gov.cn", "试验线 环境影响 批复",
                            ("direction", "willingness", "pain")),
    "environmental_pilot": ("Q08", "S29", "gov.cn", "研发中心 环境影响",
                            ("direction", "willingness")),
    "investment_filing": ("Q27", "S11", "", "变更募集资金用途",
                          ("purchasing_power", "automation")),
    "investment_archive": ("Q27", "S29", "cninfo.com.cn", "募投项目",
                           ("purchasing_power", "automation")),
    "official_profile": ("Q08", "S29", "", "研发 检测",
                         ("direction", "integration")),
    "patent_method": ("Q10", "S29", "", "专利 实施例 对比例",
                      ("direction", "pain")),
}


def issuer_original_routes(
    document: DocumentVersion, text: str, issuer: str, policy: Policy,
) -> dict[str, dict]:
    """Build search hints from the named original. The registry replays this on dispatch."""
    if (not issuer or not document.publish_date
            or document.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
            or not project_publisher(document.url, policy)
            or util.norm_for_match(issuer) not in util.norm_for_match(
                f"{document.title}\n{text[:3500]}"
            )):
        return {}
    host = util.domain_of(document.url)
    annual = document.doc_type == DocType.ANNUAL_REPORT and host in _DISCLOSURE_PUBLISHERS
    company_host = stock_code = ""
    if annual:
        text_head = util.nfkc(text[:18000])
        hosts = {match[1].casefold() for match in _WEBSITE.finditer(text_head)}
        company_host = hosts.pop() if len(hosts) == 1 else ""
        code = re.search(r"(?:股票|证券|公司)代码\s*[:：]?\s*(\d{6})(?!\d)", text_head[:3000])
        stock_code = code[1] if code else ""
    routes = {}
    for kind, (card, source, domain, terms, dimensions) in _ROUTES.items():
        if not annual and not kind.startswith("environmental_"):
            continue
        if kind == "official_profile":
            if not company_host:
                continue
            if policy.domain_allowed(f"https://{company_host}/"):
                domain = company_host
            else:
                domain = "gov.cn"
        if annual and kind == "environmental_pilot":
            facility = re.search(
                rf"(?:{re.escape(issuer)}|本公司)(?:正在|已|拟)?(?:建设|新建|扩建)?"
                rf"(研发中心|中试|{_CENTRE}|实验室)",
                text,
            )
            if facility:
                terms = f"{facility[1]} 环境影响"
        if kind == "patent_method":
            product = re.search(r"(?:主要产品为|主营产品包括)\s*([^,，、。;\n]{2,14})", text)
            if product:
                terms = f"{product[1]} {terms}"
        query = f'"{issuer}" {terms}' if source == "S29" else f"{stock_code or issuer} {terms}"
        routes[kind] = {"card": card, "source": source, "domain": domain, "query": query,
                        "stock_code": stock_code, "dimensions": dimensions}
    return routes


def _profile_subject(title: str, alias: SecuritiesAlias) -> bool:
    """Require an issuer title segment, not a substring of another company's name."""
    for part in re.split(r"[-—_|:·»]", title):
        if part == alias.short_name:
            return True
        if part.startswith(alias.short_name) and _PROFILE.match(part[len(alias.short_name):]):
            return True
    return False


def _intake_project(excerpt: str, issuer: str) -> bool:
    """Keep the owner and facility in the same short project name on a generic notice."""
    if not issuer:
        return False
    for match in re.finditer(re.escape(issuer) + r"([^,，;。:、|]{2,60}?项目)", excerpt):
        project = match[1]
        if "公司" not in project and _FACILITY.search(project):
            return True
    return False


def issuer_candidate_publisher(
    url: str, title: str, snippet: str, *, issuer: str,
    route: str, domain: str, alias: SecuritiesAlias | None,
) -> str:
    """Identify same-issuer discovery metadata whose wording warrants semantic review.

    Args:
        url: Public URL already verified against the domain policy.
        title: Public search title.
        snippet: Public search excerpt.
        issuer: The canonical legal entity name.
        route: Type of the already authorized follow-up or an ordinary card.
        domain: Official site from the same opportunity's original, or disclosure domain.
        alias: A securities alias verified independently of this search.
    """
    host = util.domain_of(url)
    domain = util.domain_of(f"https://{domain}/") if domain else ""
    excerpt = util.norm_for_match(f"{title} {snippet}")
    subject = util.norm_for_match(issuer)
    if not subject:
        return ""
    if issuer_candidate_conflict(excerpt, issuer):
        return ""
    codes = set(re.findall(r"(?:股票|证券|公司)代码:?(\d{6})(?!\d)", excerpt))
    if codes and (not alias or codes != {alias.stock_code}):
        return ""
    if route == "investment_archive":
        if (
            domain == "cninfo.com.cn"
            and (host == domain or host.endswith(f".{domain}"))
            and subject in excerpt
            and re.search(r"募投|募集资金", excerpt)
        ):
            return "issuer_disclosure"
    elif route in {"official_profile", ""} and domain and domain != "gov.cn" and host == domain:
        return "issuer_website"
    return ""


def issuer_candidate_conflict(excerpt: str, issuer: str) -> bool:
    """Reject competing company names and explicit agency in an exploration original."""
    subject = util.norm_for_match(issuer)
    remaining = util.norm_for_match(excerpt).replace(subject, "") if subject else excerpt
    return bool(re.search(
        r"有限公司|有限责任公司|集团公司|另[一其]|外部单位|关联企业|兄弟单位", remaining,
    ))


def industry_official_hit(
    kind: str, url: str, title: str, excerpt: str, *, named: bool, policy: Policy,
    issuer: str = "", alias: SecuritiesAlias | None = None,
) -> int | None:
    """Rank metadata for a bounded original read without establishing evidence ownership."""
    if not policy.domain_allowed(url):
        return None
    host = util.domain_of(url)
    title = util.norm_for_match(title)
    summary = util.norm_for_match(excerpt)
    if kind in {"official_profile", "investment_archive"} or kind.startswith("environmental_"):
        if _OTHER_UNIT.search(title) or _OTHER_UNIT.search(summary):
            return None
        if issuer and re.search(r"有限公司|有限责任公司", title.replace(issuer, "")):
            return None
        if alias:
            codes = re.findall(r"(?:股票|证券|公司)代码:?(\d{6})(?!\d)", summary)
            if set(codes) - {alias.stock_code}:
                return None
            if kind == "official_profile" and not host.endswith(".gov.cn"):
                named = named or _profile_subject(title, alias)
            elif kind == "investment_archive":
                record = securities_discovery_candidate(alias, url, title, excerpt)
                named = named or bool(record and record.kind == "official_original")
    if not named:
        return None
    if kind.startswith("environmental_"):
        lab = _FACILITY.search(title)
        environment = re.search(r"环评|环境影响|环审", title)
        decision = bool(re.search(r"批复|审批决定", title))
        if not host.endswith(".gov.cn") or not environment:
            return None
        if kind == "environmental_decision" and not decision:
            return None
        if lab:
            return 16 + decision
        if re.search(r"受理|拟审批|审批公示|审批决定", title) and "生产线" not in title:
            return 14 if _intake_project(summary, issuer) else None
        return None
    if kind == "investment_archive":
        if host != "cninfo.com.cn" and not host.endswith(".cninfo.com.cn"):
            return None
        if "募集资金" in title and re.search(r"变更|调整|用途", title):
            return 14
        project = re.search(r"募投项目|募集资金投资项目", title)
        progress = re.search(r"延期|进展|实施|变更|调整|建设|投产|结项|终止", title)
        return 15 if project and progress else None
    if kind == "patent_method":
        return 14 if (host.endswith(".gov.cn") or host == "patentscope.wipo.int") and re.search(
            r"(?<![A-Z0-9])CN\s*\d{8,12}\s*[A-Z]\d?(?![A-Z0-9])", excerpt, re.IGNORECASE
        ) else None
    if kind == "official_profile":
        if _PROFILE.search(title):
            return 12
        section = re.search(r"科技创新|技术创新|技术研发|质量管理|质量保障", title)
        if section and _PROFILE.search(summary):
            return 11
    return None


def environmental_decision_route(
    observations: Iterable[ToolObservation], issuer: str, policy: Policy, cutoff: str,
) -> dict | None:
    """A matched official intake listing can nominate the related approval search."""
    if not issuer:
        return None
    for observation in observations:
        for item in observation.items:
            route = (item.identifiers or {}).get("search_mode")
            if (route not in {"industry_environmental_trial", "industry_environmental_pilot"}
                    or not project_publisher(item.url, policy)
                    or not util.domain_of(item.url).endswith(".gov.cn")
                    or (item.publish_date and item.publish_date > cutoff)):
                continue
            name = re.search(
                rf"{re.escape(issuer)}\s*([^《》:：]{{6,95}}?)\s*环境影响(?:报告[表书]|评价)",
                item.title,
            )
            if name and "受理" in item.title:
                title = util.norm_text(name[1])
                return {"card": "Q08", "source": "S29", "domain": "gov.cn", "stock_code": "",
                        "query": f'"{issuer}" "{title}" 批复 审批决定',
                        "dimensions": ("direction", "willingness", "pain")}
    return None

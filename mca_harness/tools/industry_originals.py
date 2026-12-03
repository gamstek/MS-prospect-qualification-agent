"""Official issuer discovery routes, grounded in a previously read official disclosure."""

from __future__ import annotations

import re

from .. import util
from ..domain import AccessLevel, DocType
from .connectors.project_trace import project_publisher


_DISCLOSURE_PUBLISHERS = {"static.cninfo.com.cn", "static.sse.com.cn", "disc.static.szse.cn", "disc.szse.cn"}
_ROUTES = {
    "environmental_trial": ("Q08", "S29", "gov.cn", "试验线 环境影响 批复",
                            ("direction", "willingness", "pain")),
    "environmental_pilot": ("Q08", "S29", "gov.cn", "中试 实验室 环境影响报告",
                            ("direction", "willingness")),
    "investment_filing": ("Q27", "S11", "", "变更募集资金用途",
                          ("purchasing_power", "automation")),
    "investment_archive": ("Q27", "S29", "cninfo.com.cn", "募集资金 用途 变更 技改 公告",
                           ("purchasing_power", "automation")),
    "official_profile": ("Q08", "S29", "", "企业技术中心 研发 检测",
                         ("direction", "integration")),
    "patent_method": ("Q10", "S29", "", "专利 实施例 对比例",
                      ("direction", "pain")),
}


def issuer_original_routes(document, text: str, issuer: str, policy) -> dict[str, dict]:
    if (not issuer or not document.publish_date
            or document.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
            or not project_publisher(document.url, policy)
            or util.norm_for_match(issuer) not in util.norm_for_match(f"{document.title}\n{text[:3500]}")):
        return {}
    host = util.domain_of(document.url)
    annual = document.doc_type == DocType.ANNUAL_REPORT and host in _DISCLOSURE_PUBLISHERS
    company_host = stock_code = ""
    if annual:
        text_head = util.nfkc(text[:18000])
        profile = re.search(r"(?m)^\s*(?:公司网址|公司网站|互联网网址)\s*[:：]?\s*"
                            r"(?:https?://)?((?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+)(?=[/\s]|$)", text_head, re.I)
        company_host = (profile[1] if profile else "").casefold()
        code = re.search(r"(?:股票|证券|公司)代码\s*[:：]?\s*(\d{6})(?!\d)", text_head[:3000])
        stock_code = code[1] if code else ""
    routes = {}
    for kind, (card, source, domain, terms, dimensions) in _ROUTES.items():
        if not annual and kind in {"investment_filing", "investment_archive", "official_profile", "patent_method"}:
            continue
        if kind == "official_profile":
            if not company_host:
                continue
            if policy.domain_allowed(f"https://{company_host}/"):
                domain = company_host
            else:
                domain = "gov.cn"
        if kind == "patent_method":
            product = re.search(r"(?:主要产品为|主营产品包括)\s*([^,，、。;\n]{2,14})", text)
            if product:
                terms = f"{product[1]} {terms}"
        query = f'"{issuer}" {terms}' if source == "S29" else f"{stock_code or issuer} {terms}"
        routes[kind] = {"card": card, "source": source, "domain": domain, "query": query,
                        "stock_code": stock_code, "dimensions": dimensions}
    return routes


def industry_official_hit(kind: str, url: str, title: str, excerpt: str, *, named: bool, policy) -> int | None:
    if not named or not policy.domain_allowed(url):
        return None
    host = util.domain_of(url)
    if kind.startswith("environmental_"):
        lab = re.search(r"试验线|实验室|试验平台|中试|研发|检测中心|质检中心", title)
        environment = re.search(r"环评|环境影响|环审", title)
        decision = bool(re.search(r"批复|审批决定", title))
        return (16 + decision if host.endswith(".gov.cn") and lab and environment
                and (kind != "environmental_decision" or decision) else None)
    if kind == "investment_archive":
        return 14 if (host == "cninfo.com.cn" or host.endswith(".cninfo.com.cn")) and (
            "募集资金" in title and re.search(r"变更|调整|用途", title)) else None
    if kind == "patent_method":
        return 14 if (host.endswith(".gov.cn") or host == "patentscope.wipo.int") and re.search(
            r"(?<![A-Z0-9])CN\s*\d{8,12}\s*[A-Z]\d?(?![A-Z0-9])", excerpt, re.I) else None
    if kind == "official_profile":
        return 12 if re.search(r"企业技术中心|研发中心|检测中心|研发平台", title) else None
    return None


def environmental_decision_route(observations, issuer: str, policy, cutoff: str) -> dict | None:
    """A matched official intake listing can nominate the related approval search."""
    if not issuer:
        return None
    for observation in observations:
        for item in observation.items:
            route = (item.identifiers or {}).get("search_mode")
            if (route not in {"industry_environmental_trial", "industry_environmental_pilot"}
                    or not project_publisher(item.url, policy) or not util.domain_of(item.url).endswith(".gov.cn")
                    or (item.publish_date and item.publish_date > cutoff)):
                continue
            name = re.search(rf"{re.escape(issuer)}\s*([^《》:：]{{6,95}}?)\s*环境影响(?:报告[表书]|评价)", item.title)
            if name and "受理" in item.title:
                title = util.norm_text(name[1])
                return {"card": "Q08", "source": "S29", "domain": "gov.cn", "stock_code": "",
                        "query": f'"{issuer}" "{title}" 批复 审批决定',
                        "dimensions": ("direction", "willingness", "pain")}
    return None

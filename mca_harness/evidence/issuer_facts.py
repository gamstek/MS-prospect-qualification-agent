"""Extract narrowly scoped identity and activity from an issuer's annual report."""

from __future__ import annotations

import re

from .. import util
from ..domain import CitationExcerpt, ClaimProposal, Dimension, Track
from .financial_tables import issuer_annual_original


_CODE = re.compile(r"(?m)^[^\S\n]*(?:证券|股票|公司)代码\s*:\s*([0-9]{6})(?![0-9])[^\n]*")
_PRODUCT_ACTIVITY = re.compile(
    r"(?:公司(?:主要)?从事|公司主营业务(?:为|是|包括)|主要产品(?:为|包括))[^。；]{12,220}[。；]")
_MATERIAL_ACTIVITY = re.compile(r"材料|合金|金属|矿物|陶瓷|玻璃|石墨|铜箔|箔材|电极|聚合物|涂层|纤维|粉体")


def issuer_profile_proposals(document, text: str, entity, opportunity) -> list[ClaimProposal]:
    if opportunity.track != Track.INDUSTRY or opportunity.parent_opportunity_id:
        return []
    issuer = entity.canonical_name
    if not issuer_annual_original(document, text, issuer):
        return []
    source = util.nfkc(text)
    pages = (document.identifiers or {}).get("pdf_page_ranges") or ()

    def citation(match: re.Match) -> CitationExcerpt:
        page = next((i for i, (start, end) in enumerate(pages, 1)
                     if start <= match.start() and match.end() <= end), None)
        return CitationExcerpt(match[0].strip(), f"第{page}页" if page else "年度报告正文")

    def propose(key: str, fact_class: str, fact: str, passage: CitationExcerpt, extra=()) -> ClaimProposal:
        return ClaimProposal(judgment_key=key, dimension=Dimension.DIRECTION, fact=fact,
                             quote=passage.quote, locator=passage.locator, document_id=document.document_id,
                             source_id=document.source_id, applicable_unit=opportunity.execution_unit,
                             fact_class=fact_class, additional_citations=extra)

    proposals = []
    cover = re.search(rf"(?m)^{re.escape(issuer)}[ \t]*20\d{{2}}[ \t]*年(?:年度|度)?报告[ \t]*$", source[:800])
    code = _CODE.search(source[:1300])
    if cover and code:
        proposals.append(propose("DIR-IDENTITY", "direction.identity",
                                 f"该年度报告的披露主体为{issuer}，证券代码 {code[1]}。",
                                 citation(cover), (citation(code),)))
    for activity in _PRODUCT_ACTIVITY.finditer(source):
        if _MATERIAL_ACTIVITY.search(activity[0]) and re.search(r"研发|研究|生产|制造|产品", activity[0]):
            fact = re.split(r"[，,]\s*公司", activity[0], maxsplit=1)[0]
            proposals.append(propose("DIR-MENTION", "direction.mention", util.norm_text(fact), citation(activity)))
            break
    return proposals

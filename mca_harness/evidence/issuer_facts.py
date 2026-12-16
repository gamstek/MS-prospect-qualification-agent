"""Extract narrowly scoped facts from an issuer's annual report."""

from __future__ import annotations

import re

from .. import util
from ..config import Config
from ..domain import (
    CitationExcerpt, ClaimProposal, Dimension, DocumentVersion, Entity, Opportunity, Track,
)
from .financial_tables import (
    annual_issuer_rd_expense_proposal, annual_revenue_proposals, issuer_annual_original,
)


_CODE = re.compile(r"(?m)^[^\S\n]*(?:证券|股票|公司)代码\s*:\s*([0-9]{6})(?![0-9])[^\n]*")
_PRODUCT_ACTIVITY = re.compile(
    r"(?:公司(?:主要)?从事|公司主营业务(?:为|是|包括)|主要产品(?:为|包括))[^。；]{12,220}[。；]")
_MATERIAL_ACTIVITY = re.compile(r"材料|合金|金属|矿物|陶瓷|玻璃|石墨|铜箔|箔材|电极|聚合物|涂层|纤维|粉体")
_LAB_PLATFORM = (
    r"(?:[一二三四五六七八九十两数\d]+[个套座大台]\s*)?"
    r"(?:实验室|高通量)\s*自动化(?:管理)?(?:平台|系统)"
)
_PLATFORM_ACTIVATION = (
    rf"(?:(?:实现|完成)\s*{_LAB_PLATFORM}\s*(?:的\s*)?(?:上线|投用|投运)"
    rf"|(?:已经|已|正式)?\s*(?:上线|启用|投用)(?:了)?\s*{_LAB_PLATFORM}"
    rf"|{_LAB_PLATFORM}\s*(?:已经|已|正式)(?:上线|投用|投运))"
)
_UNBOUND_ACTIVATION = re.compile(r"计划|拟|预计|将于|有望|目标是|尚未|客户|供应商|合作方")


def _excerpt(document: DocumentVersion, match: re.Match[str]) -> CitationExcerpt:
    pages = (document.identifiers or {}).get("pdf_page_ranges") or ()
    page = next((i for i, (start, end) in enumerate(pages, 1)
                 if start <= match.start() and match.end() <= end), None)
    return CitationExcerpt(match[0].strip(), f"第{page}页" if page else "年度报告正文")


def issuer_automation_mention_proposal(
    document: DocumentVersion, text: str, entity: Entity, opportunity: Opportunity,
) -> ClaimProposal | None:
    """Propose the weak automation tier for an issuer's own disclosed platform activation."""
    issuer = entity.canonical_name
    if (opportunity.track != Track.INDUSTRY or opportunity.parent_opportunity_id
            or util.norm_for_match(opportunity.execution_unit) != util.norm_for_match(issuer)
            or not issuer_annual_original(document, text, issuer)):
        return None
    heading = (
        rf"{re.escape(util.nfkc(issuer))}[ \t]*(?:\r?\n[ \t]*)?"
        rf"20\d{{2}}[ \t]*年(?:年度|度)?报告[ \t]*(?=\r?\n|$)"
    )
    if not re.match(heading, util.nfkc(text[:800]).lstrip()):
        return None
    # Anchor the activation to the issuer's own statement and to a completed action.
    statement = (
        rf"(?:^|(?<=[。！？]))[ \t]*(?:{re.escape(issuer)}|本公司|本集团|公司|集团)"
        rf"(?P<action>\s*(?:报告期内[，,]?\s*|聚焦[^，,。！？；]{{1,100}}[，,]\s*)?"
        rf"{_PLATFORM_ACTIVATION})(?=$|[，,。；！？\r\n])[。！？]?"
    )
    for match in re.finditer(statement, text, re.MULTILINE):
        action = match["action"]
        if _UNBOUND_ACTIVATION.search(action):
            continue
        passage = _excerpt(document, match)
        return ClaimProposal(
            judgment_key="AUT-MENTION", dimension=Dimension.AUTOMATION,
            fact=f"{issuer}{util.norm_text(action)}。", quote=passage.quote, locator=passage.locator,
            document_id=document.document_id, source_id=document.source_id, proposed_anchor=1,
            applicable_unit=opportunity.execution_unit, fact_class="automation.mention",
        )
    return None


def overlaps_issuer_automation_mention(proposal: ClaimProposal, original: ClaimProposal) -> bool:
    """Identify a second citation of the same disclosed automation event."""
    if (proposal.judgment_key != original.judgment_key
            or proposal.document_id != original.document_id
            or proposal.support != original.support
            or proposal.claim_scope != original.claim_scope
            or (proposal.applicable_unit and util.norm_for_match(proposal.applicable_unit)
                != util.norm_for_match(original.applicable_unit))
            or util.norm_for_match(proposal.fact).rstrip("。.!！?？")
                != util.norm_for_match(original.fact).rstrip("。.!！?？")):
        return False
    quote = util.norm_for_match(proposal.quote).rstrip("。.!！?？")
    original_quote = util.norm_for_match(original.quote).rstrip("。.!！?？")
    return bool(quote and (quote in original_quote or original_quote in quote))


def issuer_profile_proposals(document, text: str, entity, opportunity) -> list[ClaimProposal]:
    if opportunity.track != Track.INDUSTRY or opportunity.parent_opportunity_id:
        return []
    issuer = entity.canonical_name
    if not issuer_annual_original(document, text, issuer):
        return []
    source = util.nfkc(text)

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
                                 _excerpt(document, cover), (_excerpt(document, code),)))
    for activity in _PRODUCT_ACTIVITY.finditer(source):
        if _MATERIAL_ACTIVITY.search(activity[0]) and re.search(r"研发|研究|生产|制造|产品", activity[0]):
            fact = re.split(r"[，,]\s*公司", activity[0], maxsplit=1)[0]
            proposals.append(propose("DIR-MENTION", "direction.mention", util.norm_text(fact),
                                     _excerpt(document, activity)))
            break
    return proposals


def issuer_report_proposals(
    document: DocumentVersion, text: str, entity: Entity, opportunity: Opportunity, config: Config,
) -> list[ClaimProposal]:
    """Extract the fields already covered by issuer annual-report rules."""
    proposals = annual_revenue_proposals(document, text, entity, opportunity, prefer_group=True)
    if rd_expense := annual_issuer_rd_expense_proposal(document, text, entity, opportunity, config):
        proposals.append(rd_expense)
    proposals.extend(issuer_profile_proposals(document, text, entity, opportunity))
    if automation := issuer_automation_mention_proposal(document, text, entity, opportunity):
        proposals.append(automation)
    return proposals

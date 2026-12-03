"""Ground issuer financial figures in the original statement and reporting-period column."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from .. import util
from ..domain import AccessLevel, CitationExcerpt, ClaimProposal, Dimension, DocType, Support, Track


_DISCLOSURES = {"static.cninfo.com.cn", "www.cninfo.com.cn", "static.sse.com.cn", "www.sse.com.cn",
                "disc.static.szse.cn", "disc.szse.cn"}
_STATEMENT = re.compile(r"(?m)^\s*(合并利润表|母公司利润表)\s*$")
_PERIOD = re.compile(r"(?m)^\s*(20\d{2})\s*年\s*1\s*[-–—至]\s*12\s*月\s*$")
_UNIT = re.compile(r"单位\s*:\s*(亿元|万元|元)\s+币种\s*:\s*人民币")
_COLUMNS = re.compile(r"(?m)^\s*项目\s+(?:附注\s+)?(20\d{2})\s*年(?:度)?\s+(20\d{2})\s*年(?:度)?\s*$")
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_AMOUNT = re.compile(rf"(?<![\d.,])({_NUMBER})\s*(亿元|万元|元)(?![/每])")
_REVENUE = re.compile(rf"(?m)^\s*(?:一、\s*|其中\s*:\s*)?营业收入(?:\s+[^\n ]+、\s*\d+)?\s+"
                      rf"({_NUMBER})\s+(-?{_NUMBER}|-)\s*$")
_RD_EXPENSE = re.compile(rf"(?m)^[ \t]*研发费用(?:[ \t]+[^\n ]+、[ \t]*\d+)?[ \t]+"
                         rf"({_NUMBER})[ \t]+(-?{_NUMBER}|-)[ \t]*$")
_SCALE = {"元": 1, "万元": 10_000, "亿元": 100_000_000}
ISSUER_RD_EXPENSE_WEAK_FLAG = "qualification.industry_issuer_rd_expense_weak"
ISSUER_RD_EXPENSE_WEAK_REASON = "ISSUER_RD_EXPENSE_WEAK_EVIDENCE"


@dataclass(frozen=True)
class StatementCell:
    fiscal_year: str
    scope: str
    yuan: Decimal
    row: CitationExcerpt
    header: CitationExcerpt


def issuer_annual_original(document, text: str, issuer: str) -> bool:
    return bool(issuer and document.doc_type == DocType.ANNUAL_REPORT
                and document.access_level in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
                and util.domain_of(document.url) in _DISCLOSURES and document.publish_date
                and util.norm_for_match(issuer) in util.norm_for_match(text[:1300]))


def _statement_cells(document, text: str, issuer: str, *, metric: str,
                     row_pattern: re.Pattern, row_distance: int, entity_only: bool = False) -> list[StatementCell]:
    if not issuer_annual_original(document, text, issuer):
        return []
    ranges = (document.identifiers or {}).get("pdf_page_ranges") or ()
    cells = []
    for page_no, (start, end) in enumerate(ranges, 1):
        if not 0 <= start < end <= len(text):
            continue
        page = util.nfkc(text[start:end])
        headings = list(_STATEMENT.finditer(page))
        for index, heading in enumerate(headings):
            if entity_only and heading[1] != "母公司利润表":
                continue
            section = page[heading.end():headings[index + 1].start() if index + 1 < len(headings) else len(page)]
            period, currency, columns = _PERIOD.search(section), _UNIT.search(section), _COLUMNS.search(section)
            if not (period and currency and columns and period[1] == columns[1]
                    and int(columns[1]) == int(columns[2]) + 1):
                continue
            row = row_pattern.search(section, columns.end())
            if not row or row.start() - columns.end() > row_distance:
                continue
            scope = "group" if heading[1] == "合并利润表" else "entity"
            locator = f"第{page_no}页 {heading[1]}"
            amount = Decimal(row[1].replace(",", "")) * _SCALE[currency[1]]
            cells.append(StatementCell(period[1], scope, amount,
                                       CitationExcerpt(row[0].strip(), f"{locator} {metric}行"),
                                       CitationExcerpt(page[heading.start():heading.end() + columns.end()].strip(),
                                                       f"{locator} 报告期、单位、币种和列头")))
    return cells


def annual_revenue_cells(document, text: str, issuer: str) -> list[StatementCell]:
    return _statement_cells(document, text, issuer, metric="营业收入", row_pattern=_REVENUE, row_distance=360)


def annual_revenue_proposals(document, text, entity, opportunity) -> list[ClaimProposal]:
    if opportunity.track != Track.INDUSTRY or opportunity.parent_opportunity_id:
        return []
    issuer = entity.canonical_name
    return [ClaimProposal(
        judgment_key="PUR-GROUP-REVENUE", dimension=Dimension.PURCHASING_POWER,
        fact=f"{issuer}{cell.fiscal_year}年度{'合并' if cell.scope == 'group' else '母公司单体'}营业收入"
             f"为 {cell.yuan:,.2f} 元人民币。",
        quote=cell.row.quote, locator=cell.row.locator, document_id=document.document_id,
        source_id=document.source_id, support=Support.SUPPORT, applicable_unit=opportunity.execution_unit,
        claim_scope="group", fact_class="purchase.group_revenue", additional_citations=(cell.header,),
    ) for cell in annual_revenue_cells(document, text, issuer)]


def cited_annual_revenue(document, text: str, issuer: str, fact: str, passages) -> bool:
    """A financial amount can inherit its unit only from its own statement header."""
    amounts = list(_AMOUNT.finditer(fact))
    if len(amounts) != 1 or re.search(r"同比|环比|增长|下降|[%％]", fact):
        return False
    match = amounts[0]
    amount = Decimal(match[1].replace(",", "")) * _SCALE[match[2]]
    for cell in annual_revenue_cells(document, text, issuer):
        label = "合并" if cell.scope == "group" else "单体"
        if (amount == cell.yuan and re.search(rf"{cell.fiscal_year}\s*年", fact) and label in fact
                and all(any(util.find_quote(citation.quote, passage).found for passage in passages)
                        for citation in (cell.row, cell.header))):
            return True
    return False


def annual_issuer_rd_expense_proposal(document, text, entity, opportunity, config) -> ClaimProposal | None:
    """Use the reporting issuer's own booked R&D expense as a level-one capacity signal."""
    issuer = entity.canonical_name
    if (not config.thresholds.get(ISSUER_RD_EXPENSE_WEAK_FLAG, False)
            or opportunity.track != Track.INDUSTRY or opportunity.opportunity_type != "research_task"
            or opportunity.parent_opportunity_id or opportunity.project_ref or not issuer
            or util.norm_for_match(opportunity.execution_unit) != util.norm_for_match(issuer)):
        return None
    cells = _statement_cells(document, text, issuer, metric="研发费用", row_pattern=_RD_EXPENSE,
                             row_distance=1800, entity_only=True)
    if len(cells) != 1:
        return None
    cell = cells[0]
    cover = rf"(?m)^{re.escape(issuer)}[ \t]*{cell.fiscal_year}[ \t]*年(?:年度|度)?报告[ \t]*$"
    if re.search(cover, util.nfkc(text[:1300])) is None:
        return None
    min_year = str(config.thresholds.get("qualification.industry_fiscal_year_min", "") or "")
    publication = util.parse_date(document.publish_date)
    if (cell.yuan <= 0 or (min_year and cell.fiscal_year < min_year)
            or not publication or int(cell.fiscal_year) >= publication.year):
        return None
    return ClaimProposal(
        judgment_key="PUR-WEAK", dimension=Dimension.PURCHASING_POWER, fact_class="purchase.weak_signal",
        fact=f"{issuer}{cell.fiscal_year}年度母公司单体利润表列示研发费用 {cell.yuan:,f} 元人民币。",
        quote=cell.row.quote, locator=cell.row.locator, document_id=document.document_id,
        source_id=document.source_id, applicable_unit=opportunity.execution_unit,
        additional_citations=(cell.header,),
    )


def cited_annual_issuer_rd_expense(proposal, document, text, entity, opportunity, config) -> bool:
    if entity is None or proposal.claim_scope != "unit" or proposal.proposed_anchor not in (None, 1):
        return False
    if util.norm_for_match(proposal.applicable_unit) != util.norm_for_match(opportunity.execution_unit):
        return False
    expected = annual_issuer_rd_expense_proposal(document, text, entity, opportunity, config)
    return bool(expected and util.norm_text(proposal.fact) == util.norm_text(expected.fact)
                and all(any(util.find_quote(required.quote, supplied.quote).found for supplied in proposal.citations)
                        for required in expected.citations))

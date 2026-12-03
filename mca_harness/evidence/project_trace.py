"""Produce scoped project facts without transferring dates, amounts or status across projects."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from .. import util
from ..domain import AccessLevel, CitationExcerpt, ClaimProposal, Dimension, DocType, Support, Track, WindowStatus
from ..tools.annual_project_rows import (construction_budget_rows, construction_progress_row,
                                         has_positive_closing_book_value, has_report_issuer)
from ..tools.connectors.project_trace import project_in


_AUTOMATION = re.compile(r"(?:开发实施|完成开发|完成.{0,8}部署|已部署|已实施).{0,14}(?:智能化|自动化)?控制系统")
_PREPARATION = re.compile(r"(?:转产|投运|投产)前.{0,6}准备|(?:正|正在|积极)推进.{0,75}(?:转产|试运行)")
_CLOSEOUT = re.compile(r"已达到(?:预计|预定)?可使用状态|满足结项条件|(?:审议|同意|完成).{0,45}项目结项|节余募集资金.{0,10}补充流动资金")
_ENV_ACCEPTANCE = re.compile(r"(?:通过|完成|已).{0,14}竣工(?:环保|环境保护)验收")
_OPERATION = re.compile(r"(?:正式投产|已投产|已投入运行|正式投入运行|连续运行|完成(?:计量)?校准|完成计量检定|"
                        r"已启用|在部分生产线上?启用)")
_EQUIPMENT = re.compile(r"(?:检验|检测|测试|计量)(?:仪器|设备|系统|仪|试验机)|实验室设备")
_MONEY = re.compile(r"(?:预算|限价|采购金额|购置费).{0,24}\d[\d,.，]*(?:万|亿)?元")
_PLACEMENT = re.compile(r"建设单位|实施主体|实施单位|建设地点|实施地点|检测评价|检测中心|验收监测")
_QUALIFIED = re.compile(r"(?:尚未|并未|未能|未|拟|将|计划|投运前|投产前)[^。；]{0,28}(?:投产|投入运行|连续运行|校准|检定|验收)")
_SUBSIDIARY_GLOSSARY = re.compile(
    r"\s*([^\s指]{3,18})\s+指\s+([^,，。]{6,60}(?:有限公司|有限责任公司))"
    r"\s*[,，]\s*(?:系|为)公司(?:全资|控股)子公司[^。]*\s*"
)
_FACT_CLASSES = {
    "AUT-PARTIAL": "automation.partial",
    "DIR-IDENTITY": "direction.identity",
    "PUR-AMOUNT-OWNER": "purchase.amount_or_owner",
    "WIL-TASK": "willingness.owned_task",
}


def annual_project_budget_facts(document, text: str, opportunity, *, scope: Mapping | None = None) -> list[ClaimProposal]:
    """Preserve the annual-report engineering budget on its exact child project."""
    if not (document.source_id == "S11" and document.doc_type is DocType.ANNUAL_REPORT
            and document.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            and document.publish_date and util.domain_of(document.url) in {"cninfo.com.cn", "static.cninfo.com.cn"}
            and document.run_id == opportunity.run_id
            and document.document_id == opportunity.origin_document_id
            and opportunity.track is Track.INDUSTRY and opportunity.opportunity_type == "project_research"
            and opportunity.parent_opportunity_id and opportunity.execution_unit and opportunity.title):
        return []
    if scope is not None and (scope.get("kind") != "budget" or scope.get("title") != opportunity.title
                              or scope.get("origin_document_id") != document.document_id
                              or scope.get("subject") != opportunity.execution_unit):
        return []
    identifiers = document.identifiers or {}
    ranges = identifiers.get("pdf_page_ranges") or ()
    rows = construction_budget_rows(text, ranges, identifiers.get("pdf_budget_pages") or ())
    wanted = util.norm_for_match(opportunity.title).casefold()
    matching = [row for row in rows if util.norm_for_match(row["project_title"]).casefold() == wanted]
    if len(matching) != 1:
        return []
    row = matching[0]
    project_id = row.get("project_id")
    if project_id and opportunity.project_ref and util.norm_for_match(project_id) != util.norm_for_match(opportunity.project_ref):
        return []
    expected_owner = row.get("stated_entity", "")
    if expected_owner and util.norm_for_match(expected_owner) != util.norm_for_match(opportunity.execution_unit):
        return []
    try:
        budget = Decimal(row.get("budget_amount", ""))
    except (InvalidOperation, TypeError):
        return []
    if not budget.is_finite() or budget <= 0 or row.get("budget_unit") not in {"元", "万元", "亿元"}:
        return []

    glossary = str((scope or {}).get("subject_relation_quote") or "")
    relation = _SUBSIDIARY_GLOSSARY.fullmatch(glossary)
    explicit_unit = bool(expected_owner) or bool(
        relation and util.find_quote(glossary, text).found
        and wanted.startswith(util.norm_for_match(relation[1]).casefold())
        and util.norm_for_match(relation[2]) == util.norm_for_match(opportunity.execution_unit)
        and util.norm_for_match(str(scope.get("issuer") or "")) != util.norm_for_match(opportunity.execution_unit)
    )
    window = opportunity.window_status
    open_project_funding = (explicit_unit and bool(row.get("currency"))
                            and not window.terminal_for_new_purchase and window is not WindowStatus.CLOSED_PENDING_RESULT)
    amount = f"{row.get('currency', '')}{format(budget, ',f')}{row['budget_unit']}"
    header_page = row["header_page"]
    return [ClaimProposal(
        judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
        fact=f"年报在建工程表列明《{opportunity.title}》工程预算数为{amount}，表头位于 PDF 第 {header_page} 页。",
        quote=row["row_quote"], locator=f"PDF 第 {row['page']} 页", document_id=document.document_id,
        source_id=document.source_id, support=Support.SUPPORT if open_project_funding else Support.BACKGROUND,
        proposed_anchor=2 if open_project_funding else None, applicable_unit=opportunity.execution_unit,
        fact_class="purchase.project_fund_general", candidate_opportunity_id=opportunity.opportunity_id,
    )]


def annual_project_progress_facts(document, text: str, opportunity, *, issuer: str) -> list[ClaimProposal]:
    """Keep a listed construction balance as a low-level signal for its own child project."""
    return _annual_project_disclosure_facts(document, text, opportunity, issuer=issuer, dimension=Dimension.WILLINGNESS)


def annual_project_capital_facts(document, text: str, opportunity, *, issuer: str) -> list[ClaimProposal]:
    """Record positive historical capitalization on the named child project."""
    return _annual_project_disclosure_facts(document, text, opportunity, issuer=issuer, dimension=Dimension.PURCHASING_POWER)


def _annual_project_disclosure_facts(document, text: str, opportunity, *, issuer: str,
                                     dimension: Dimension) -> list[ClaimProposal]:
    if not (issuer and document.publish_date and opportunity.title and opportunity.origin_document_id
            and document.run_id == opportunity.run_id and opportunity.track is Track.INDUSTRY
            and opportunity.opportunity_type == "project_research" and opportunity.parent_opportunity_id
            and opportunity.execution_unit and not opportunity.window_status.terminal_for_new_purchase
            and document.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            and document.locator_kind == "page"):
        return []
    url = urlsplit(document.url)
    issuer_key = util.norm_for_match(issuer)
    if not (url.scheme == "https" and not url.username and not url.password
            and url.hostname in {"cninfo.com.cn", "static.cninfo.com.cn"} and has_report_issuer(text, issuer)):
        return []
    identifiers = document.identifiers or {}
    if document.source_id == "S41" and document.doc_type is DocType.PROJECT_RECORD:
        trace = identifiers.get("project_trace") or {}
        if not (trace.get("bound") and trace.get("kind") in {"budget", "declared"}
                and trace.get("origin_document_id") == opportunity.origin_document_id
                and trace.get("issuer") == issuer and trace.get("title") == opportunity.title
                and trace.get("subject") == opportunity.execution_unit):
            return []
    elif not (document.source_id == "S11" and document.doc_type is DocType.ANNUAL_REPORT
              and util.norm_for_match(opportunity.execution_unit) == issuer_key):
        return []
    if not (row := construction_progress_row(text, identifiers.get("pdf_page_ranges") or (), opportunity.title)):
        return []
    if dimension is Dimension.PURCHASING_POWER:
        layout = (identifiers.get("pdf_construction_balance_layout") or {}).get(str(row["page"]), "")
        if not has_positive_closing_book_value(layout, row):
            return []
        key, fact_class = "PUR-WEAK", "purchase.weak_signal"
        fact = f"发行人定期报告的在建工程明细显示《{opportunity.title}》存在正的期末账面价值。"
    else:
        key, fact_class = "WIL-NEWS", "willingness.generic_news"
        fact = f"发行人定期报告的在建工程明细列有《{opportunity.title}》及其账面余额。"
    locator = f"PDF 第 {row['page']} 页"
    citations = [CitationExcerpt(row["row_quote"], locator)]
    if row["continuation_quote"]:
        citations.append(CitationExcerpt(row["continuation_quote"], f"PDF 第 {row['page'] + 1} 页"))
    return [ClaimProposal(
        judgment_key=key, dimension=dimension, fact=fact,
        quote=row["header_quote"], locator=locator, additional_citations=tuple(citations),
        document_id=document.document_id, source_id=document.source_id, support=Support.SUPPORT,
        proposed_anchor=1, applicable_unit=opportunity.execution_unit, fact_class=fact_class,
        candidate_opportunity_id=opportunity.opportunity_id,
    )]


def annual_project_progress_matches(document, text: str, opportunity, *, issuer: str,
                                    fact: str, citations) -> bool:
    """Keep the exception bound to the generated claim, including every cited page."""
    return _annual_project_disclosure_matches(document, text, opportunity, issuer=issuer, fact=fact,
                                              citations=citations, dimension=Dimension.WILLINGNESS)


def annual_project_capital_matches(document, text: str, opportunity, *, issuer: str,
                                   fact: str, citations) -> bool:
    """Validate exactly the historical book value claim and its original citations."""
    return _annual_project_disclosure_matches(document, text, opportunity, issuer=issuer, fact=fact,
                                              citations=citations, dimension=Dimension.PURCHASING_POWER)


def _annual_project_disclosure_matches(document, text: str, opportunity, *, issuer: str,
                                       fact: str, citations, dimension: Dimension) -> bool:
    for proposed in _annual_project_disclosure_facts(document, text, opportunity, issuer=issuer, dimension=dimension):
        expected = (CitationExcerpt(proposed.quote, proposed.locator), *proposed.additional_citations)
        if util.norm_text(fact) == util.norm_text(proposed.fact) and len(citations) == len(expected):
            return all(util.norm_for_match(actual.quote) == util.norm_for_match(reference.quote)
                       and util.norm_text(actual.locator) == util.norm_text(reference.locator)
                       for actual, reference in zip(citations, expected))
    return False


def project_trace_facts(document, text: str, opportunity) -> list[ClaimProposal]:
    if document.source_id != "S41":
        return []
    scope = (document.identifiers or {}).get("project_trace") or {}
    if not scope.get("bound") or not document.publish_date:
        return []
    claims = []
    seen = set()
    ranges = (document.identifiers or {}).get("pdf_page_ranges") or ()
    sections = [(page, text[start:end]) for page, (start, end) in enumerate(ranges, 1) if end > start] if ranges else [(None, text)]
    quotes = ((page, matched[0].strip()) for page, section in sections
              for matched in re.finditer(r"[^。；;]+[。；;]?" if page else r"[^。；;\n]+[。；;]?", section))
    for page, quote in quotes:
        if not 12 <= len(quote) <= 500 or not project_in(quote, scope):
            continue
        key, dimension, label, support = "WIL-TASK", Dimension.WILLINGNESS, "", Support.BACKGROUND
        if _AUTOMATION.search(quote) and not re.search(r"(?:拟|将|计划).{0,7}(?:开发|实施|部署)", quote):
            key, dimension, label = "AUT-PARTIAL", Dimension.AUTOMATION, "实施控制系统"
            if scope.get("kind") == "site":
                support = Support.SUPPORT
        elif _PREPARATION.search(quote):
            label = "转产或试运行准备"
        elif _CLOSEOUT.search(quote):
            label = "募投项目结项或达到预定可使用阶段"
        elif _ENV_ACCEPTANCE.search(quote) and not _QUALIFIED.search(quote):
            label = "竣工环保验收"
        elif _OPERATION.search(quote) and not _QUALIFIED.search(quote):
            label = "原件明确的运行或计量记录"
        elif _EQUIPMENT.search(quote) and _MONEY.search(quote):
            key, dimension, label = "PUR-AMOUNT-OWNER", Dimension.PURCHASING_POWER, "设备金额原件字段"
        elif _PLACEMENT.search(quote):
            key, dimension, label = "DIR-IDENTITY", Dimension.DIRECTION, "实施单位、地点或检测活动"
        if not label or label in seen:
            continue
        seen.add(label)
        claims.append(ClaimProposal(judgment_key=key, dimension=dimension, quote=quote,
                      fact=f"《{scope['title']}》的{label}。原件记载 {quote}",
                      locator=f"PDF 第 {page} 页" if page else "项目原文段落",
                      document_id=document.document_id, source_id=document.source_id,
                      support=support, applicable_unit=opportunity.execution_unit,
                      fact_class=_FACT_CLASSES[key]))
        if len(claims) >= 5:
            break
    return claims

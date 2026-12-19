"""Extract narrowly scoped facts from an issuer's annual report."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .. import util
from ..config import Config
from ..domain import (
    AccessLevel,
    CitationExcerpt,
    ClaimProposal,
    Dimension,
    DocType,
    DocumentVersion,
    Entity,
    Opportunity,
    Support,
    Track,
)
from ..tools.connectors.project_trace import project_publisher
from .financial_tables import (
    annual_issuer_rd_expense_proposal, annual_revenue_proposals, issuer_annual_cover,
    issuer_annual_original,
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
            or opportunity.project_ref or opportunity.lot_ref or opportunity.site
            or util.norm_for_match(opportunity.execution_unit) != util.norm_for_match(issuer)
            or not issuer_annual_original(document, text, issuer)
            or not issuer_annual_cover(text, issuer)):
        return None
    # Anchor the activation to the issuer's own statement and to a completed action.
    statement = (
        rf"(?:^|(?<=[。！？]))[ \t]*(?:{re.escape(issuer)}|本公司|公司)"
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


# --------------------------------------------------------------------------- #
# execution-site trial automation facts (merged from site_originals.py)
# --------------------------------------------------------------------------- #
_SITE_NAMED_SYSTEM = re.compile(r'["“《]([^"“”《》\n]{6,80}(?:系统|平台|产线|工作站|设备))["”》]')
_SITE_AUTO = re.compile(
    r"自动|无人(?:驾驶|化)|智能(?:化|调度|控制|操控)|数(?:字|据)采集|\b(?:LIMS|DCS|MES|SCADA)\b",
    re.I,
)
_SITE_IMPLEMENTED = re.compile(
    r"通过(?:安装|项目|交付)?验收|实现了|已(?:部署|实施|联调|投运)|"
    r"(?:完成|完成了)(?:部署|安装|联调)|(?:投入|进入)试运行"
)
_SITE_TRIAL = re.compile(r"(?:联调试运行|试运行|试生产|试运转)(?:期间|阶段|中|时)\s*[,，:：]?\s*")
_SITE_OBSERVED = re.compile(
    r"(?:累计|共|实际|已完成|完成(?:了)?)[^\d，,。；;]{0,14}"
    r"[1-9]\d*(?:\.\d+)?\s*(?:次|趟|批(?:次)?|件|组|日|天|小时|分钟|吨)"
)
_SITE_PLANNED = re.compile(
    r"(?:尚|仍)?未(?:完成|开始|通过|实现|投运|实际|试运行)|"
    r"(?:拟|计划|预计)[^，,。；;]{0,18}(?:部署|开展|进入|实施|完成|达到|通过|运行|处理)|"
    r"应在|须在|将于|如果|验收标准|试运行方案"
)
_SITE_OTHER_SYSTEM = re.compile(r"(?:另(?:一|外)个?|其他|其余|第二套)[^，,。]{0,20}(?:项目|系统|平台|产线|设备)")
_SITE_SENTENCE = re.compile(r"[^。！？\n]+[。！？]?")


def _official_site_record(document, entity, opportunity, config) -> bool:
    if not (
        config.thresholds.get("qualification.bounded_partial_evidence", False)
        and entity and opportunity
        and entity.track is Track.INDUSTRY and opportunity.track is Track.INDUSTRY
        and opportunity.opportunity_type == "site_research" and opportunity.execution_unit
        and opportunity.entity_id == entity.entity_id
        and document.run_id == opportunity.run_id == entity.run_id
        and document.source_id in {"S36", "S29"} and document.publish_date
        and document.doc_type in {DocType.NEWS, DocType.PROJECT_RECORD}
        and document.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
        and document.locator_kind != "page" and project_publisher(document.url, config.policy)
    ):
        return False
    source = config.sources.get("S36")
    host = util.domain_of(document.url)
    path = urlsplit(document.url).path
    companies = tuple((source.supports.get("companies") or ()) if source else ())
    if companies:
        return any(
            row.get("name") == entity.canonical_name and row.get("article_path")
            and host == util.domain_of(row.get("search_url") or "")
            and re.fullmatch(row["article_path"], path)
            for row in companies
        )
    identifiers = document.identifiers if isinstance(document.identifiers, dict) else {}
    official_domain = util.domain_of(str(identifiers.get("official_site_domain") or ""))
    return bool(
        identifiers.get("official_company_site") and official_domain and host == official_domain
    )


def _trial_record(trial: str, system: str) -> bool:
    if _SITE_PLANNED.search(trial) or not (stage := _SITE_TRIAL.search(trial)):
        return False
    results = trial[stage.end():]
    return bool(
        _SITE_OBSERVED.search(results)
        and (system in trial or re.match(r"(?:该|本)?系统(?:已|共|累计|实际|完成)", results))
    )


def site_automation_trial_fact(
    document, text: str, entity, opportunity, config,
) -> ClaimProposal | None:
    """Give a concrete, scoped trial two points without claiming routine operation."""
    if not _official_site_record(document, entity, opportunity, config):
        return None
    units = tuple(filter(None, (opportunity.execution_unit, *opportunity.unit_aliases)))
    site_actor = re.compile(r"(?:在|由|于)\s*(?:" + "|".join(map(re.escape, units)) + r")")
    sentences = [
        (line, match[0].strip())
        for line, paragraph in enumerate(text.splitlines(), 1)
        for match in _SITE_SENTENCE.finditer(paragraph)
        if match[0].strip()
    ]
    facts = {}
    for index, (line, quote) in enumerate(sentences):
        systems = tuple(_SITE_NAMED_SYSTEM.finditer(quote))
        if len(systems) != 1 or _SITE_PLANNED.search(quote) or not _SITE_IMPLEMENTED.search(quote):
            continue
        named, = systems
        system = named[1]
        outside_name = quote[:named.start()] + "。" + quote[named.end():]
        if not (
            _SITE_AUTO.search(system)
            and site_actor.search(outside_name)
            and 10 <= len(quote) <= 400
        ):
            continue
        for trial_line, trial in sentences[index:index + 4]:
            if _SITE_OTHER_SYSTEM.search(trial) or any(
                match[1] != system for match in _SITE_NAMED_SYSTEM.finditer(trial)
            ):
                break
            if (
                trial_line > line + 1
                or not 10 <= len(trial) <= 400
                or not _trial_record(trial, system)
            ):
                continue
            if opportunity.project_ref and not util.citations_match_project_ref(
                (quote, trial), opportunity.project_ref
            ):
                continue
            extra = (
                (CitationExcerpt(trial, f"试运行记录 · 第 {trial_line} 行"),)
                if trial != quote else ()
            )
            facts[system] = ClaimProposal(
                judgment_key="AUT-PARTIAL",
                dimension=Dimension.AUTOMATION,
                support=Support.SUPPORT,
                fact=f"第一方原文记载《{system}》试运行及其实际作业记录。",
                quote=quote,
                locator=f"系统及执行单元 · 第 {line} 行",
                document_id=document.document_id,
                source_id=document.source_id,
                applicable_unit=opportunity.execution_unit,
                proposed_anchor=2,
                fact_class="automation.partial",
                candidate_opportunity_id=opportunity.opportunity_id,
                additional_citations=extra,
            )
            break
    return next(iter(facts.values())) if len(facts) == 1 else None


def is_site_automation_trial_fact(
    proposal, document, text: str, entity, opportunity, config,
) -> bool:
    """Return True when ``proposal`` matches the site's deterministic trial fact."""
    expected = site_automation_trial_fact(document, text, entity, opportunity, config)
    return bool(expected and proposal == expected)

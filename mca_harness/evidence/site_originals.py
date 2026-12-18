"""Low-level automation evidence from an execution site's own trial report."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .. import util
from ..domain import AccessLevel, CitationExcerpt, ClaimProposal, Dimension, DocType, Support, Track
from ..tools.connectors.project_trace import project_publisher


_NAMED_SYSTEM = re.compile(r'["“《]([^"“”《》\n]{6,80}(?:系统|平台|产线|工作站|设备))["”》]')
_AUTOMATION = re.compile(r"自动|无人(?:驾驶|化)|智能(?:化|调度|控制|操控)|数(?:字|据)采集|\b(?:LIMS|DCS|MES|SCADA)\b", re.I)
_IMPLEMENTED = re.compile(r"通过(?:安装|项目|交付)?验收|实现了|已(?:部署|实施|联调|投运)|(?:完成|完成了)(?:部署|安装|联调)|(?:投入|进入)试运行")
_TRIAL = re.compile(r"(?:联调试运行|试运行|试生产|试运转)(?:期间|阶段|中|时)\s*[,，:：]?\s*")
_OBSERVED = re.compile(r"(?:累计|共|实际|已完成|完成(?:了)?)[^\d，,。；;]{0,14}"
                       r"[1-9]\d*(?:\.\d+)?\s*(?:次|趟|批(?:次)?|件|组|日|天|小时|分钟|吨)")
_PLANNED = re.compile(r"(?:尚|仍)?未(?:完成|开始|通过|实现|投运|实际|试运行)|"
                      r"(?:拟|计划|预计)[^，,。；;]{0,18}(?:部署|开展|进入|实施|完成|达到|通过|运行|处理)|"
                      r"应在|须在|将于|如果|验收标准|试运行方案")
_OTHER_SYSTEM = re.compile(r"(?:另(?:一|外)个?|其他|其余|第二套)[^，,。]{0,20}(?:项目|系统|平台|产线|设备)")
_SENTENCE = re.compile(r"[^。！？\n]+[。！？]?")


def _official_site_record(document, entity, opportunity, config) -> bool:
    if not (config.thresholds.get("qualification.bounded_partial_evidence", False)
            and entity and opportunity and entity.track is Track.INDUSTRY and opportunity.track is Track.INDUSTRY
            and opportunity.opportunity_type == "site_research" and opportunity.execution_unit
            and opportunity.entity_id == entity.entity_id and document.run_id == opportunity.run_id == entity.run_id
            and document.source_id in {"S36", "S29"} and document.publish_date
            and document.doc_type in {DocType.NEWS, DocType.PROJECT_RECORD}
            and document.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            and document.locator_kind != "page" and project_publisher(document.url, config.policy)):
        return False
    source = config.sources.get("S36")
    host = util.domain_of(document.url)
    path = urlsplit(document.url).path
    companies = tuple((source.supports.get("companies") or ()) if source else ())
    if companies:
        return any(
            row.get("name") == entity.canonical_name and row.get("article_path")
            and host == util.domain_of(row.get("search_url") or "") and re.fullmatch(row["article_path"], path)
            for row in companies
        )
    identifiers = document.identifiers if isinstance(document.identifiers, dict) else {}
    official_domain = util.domain_of(str(identifiers.get("official_site_domain") or ""))
    return bool(identifiers.get("official_company_site") and official_domain and host == official_domain)


def _trial_record(trial: str, system: str) -> bool:
    if _PLANNED.search(trial) or not (stage := _TRIAL.search(trial)):
        return False
    results = trial[stage.end():]
    return bool(_OBSERVED.search(results) and (system in trial or re.match(r"(?:该|本)?系统(?:已|共|累计|实际|完成)", results)))


def site_automation_trial_fact(document, text: str, entity, opportunity, config) -> ClaimProposal | None:
    """Give a concrete, scoped trial two points without claiming routine operation."""
    if not _official_site_record(document, entity, opportunity, config):
        return None
    units = tuple(filter(None, (opportunity.execution_unit, *opportunity.unit_aliases)))
    site_actor = re.compile(r"(?:在|由|于)\s*(?:" + "|".join(map(re.escape, units)) + r")")
    sentences = [(line, match[0].strip()) for line, paragraph in enumerate(text.splitlines(), 1)
                 for match in _SENTENCE.finditer(paragraph) if match[0].strip()]
    facts = {}
    for index, (line, quote) in enumerate(sentences):
        systems = tuple(_NAMED_SYSTEM.finditer(quote))
        if len(systems) != 1 or _PLANNED.search(quote) or not _IMPLEMENTED.search(quote):
            continue
        named, = systems
        system = named[1]
        outside_name = quote[:named.start()] + "。" + quote[named.end():]
        if not (_AUTOMATION.search(system) and site_actor.search(outside_name) and 10 <= len(quote) <= 400):
            continue
        for trial_line, trial in sentences[index:index + 4]:
            if _OTHER_SYSTEM.search(trial) or any(match[1] != system for match in _NAMED_SYSTEM.finditer(trial)):
                break
            if trial_line > line + 1 or not 10 <= len(trial) <= 400 or not _trial_record(trial, system):
                continue
            if opportunity.project_ref and not util.citations_match_project_ref((quote, trial), opportunity.project_ref):
                continue
            facts[system] = ClaimProposal(
                judgment_key="AUT-PARTIAL", dimension=Dimension.AUTOMATION, support=Support.SUPPORT,
                fact=f"第一方原文记载《{system}》试运行及其实际作业记录。",
                quote=quote, locator=f"系统及执行单元 · 第 {line} 行", document_id=document.document_id,
                source_id=document.source_id, applicable_unit=opportunity.execution_unit,
                proposed_anchor=2, fact_class="automation.partial",
                candidate_opportunity_id=opportunity.opportunity_id,
                additional_citations=(CitationExcerpt(trial, f"试运行记录 · 第 {trial_line} 行"),) if trial != quote else (),
            )
            break
    return next(iter(facts.values())) if len(facts) == 1 else None


def is_site_automation_trial_fact(proposal, document, text: str, entity, opportunity, config) -> bool:
    expected = site_automation_trial_fact(document, text, entity, opportunity, config)
    return bool(expected and proposal == expected)

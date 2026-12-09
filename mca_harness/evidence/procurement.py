"""Read the lifecycle of a specific, attributable public procurement lot."""

from __future__ import annotations

import re

from .. import util
from ..domain import AccessLevel, CitationExcerpt, ClaimProposal, Dimension
from ..tools.connectors.procurement import ProcurementNoticeAnchor, institution_procurement_anchor, notice_anchor


_STAGES = (
    ("WIL-PROC-CLOSED-PENDING", r"(?:中标|成交)候选人公示|评标(?:结果公示|报告)|开标记录"),
    ("WIL-PROC-TERMINATED", r"(?:终止|废标|流标)(?:公告|公示)"),
    ("WIL-PROC-ACCEPTED", r"(?:履约|竣工|采购)?验收(?:公告|公示|结果)"),
    ("WIL-PROC-AWARDED", r"(?:正式)?(?:中标|成交)(?:结果)?(?:公告|公示)|合同(?:公告|信息|公示)"),
    ("WIL-PROC-OPEN", r"(?:招标|采购|询价|询比|延期|更正|澄清|征集)公告"),
    ("WIL-PROC-INTENT", r"采购意向(?:公告|公开)?"),
)
_CNBM_CANDIDATE = re.compile(r"(?:(?:中标|成交)候选人(?:公示|公告)|评标结果公示|开标记录)[。.]*$")
_CNBM_TERMINATION_TITLE = re.compile(r"(?:终止|废标|流标)(?:公告|公示)[。.]*$")
_CNBM_TERMINATION_BODY = re.compile(
    r"(?:^|[。；.;])\s*(?:(?:经|因)[^。；.;]{1,80}[，,]\s*)?"
    r"(?:(?:现|决定|予以)?(?:终止|取消)(?:本项目|本标段|本次(?:招标|采购|询比|询价))"
    r"|(?:本项目|本标段|本次(?:招标|采购|询比|询价))(?:已|现|作|按|予以)?"
    r"(?:终止|废标|流标|取消)(?=处理|采购|招标|[。；，,.;\s]|$))"
)
_CNBM_AWARDEE = re.compile(
    r"^(?:[一二三四五六七八九十0-9]+[、.．]\s*)?(?:最终)?(?:中标|成交)(?:供应商|单位|人)(?:名称)?\s*[:：]\s*"
    r"(?!(?:无|暂无|待定)(?:[。；，,.;\s]|$)|无有效|无合格|无成交|无中标|未产生|未确定|尚未|拟|候选|详见|以.{1,40}为准|[-—/／])"
    r"[^\s:：。；，,.;]{2,}"
)
NOTICE_SCOPE_FIELD = re.compile(
    r"^(?:(?:[一二三四五六七八九十\d]+[、.．]|\d+[)）])\s*)?"
    r"(?:项目名称|标的名称|采购标的|采购内容|采购需求|主要用途|设备用途|用途)\s*[:：]"
)
_INSTITUTION_AWARD = re.compile(r"(?:中标|成交)(?:结果)?(?:公告|公示)|(?:采购)?合同(?:公告|公示)")
_INSTITUTION_ENDED = re.compile(r"(?:终止|废标|流标|验收)(?:结果)?(?:公告|公示)")
_INSTITUTION_AWARD_BODY = re.compile(r"^\s*(?:[一二三四五六七八九十\d]+[、.．]\s*)?"
                                      r"(?:中标|成交)(?:[（(]成交[)）])?(?:信息|供应商|结果)\s*[:：]?", re.M)


def academic_procurement_role(entity, text: str) -> bool:
    group = getattr(entity, "group_name", "") or ""
    names = (getattr(entity, "canonical_name", ""), *(getattr(entity, "aliases", ()) or ()),
             group if len(util.norm_for_match(group)) >= 4 else "")
    fields = re.findall(r"(?:使用单位|使用部门|使用课题组|实施单位|项目负责人|设备负责人)"
                        r"[^\S\n]*[:：][^\S\n]*([^\n，。；;]{2,90})", text)
    institution = util.norm_for_match(getattr(entity, "primary_unit", "") or "")
    return any(name and util.norm_for_match(name) != institution and (name in field if util.has_cjk(name) else
                         re.search(rf"(?<!\w){re.escape(name)}(?!\w)", field, re.I))
               for field in fields for name in names)


def academic_procurement_followup_stages(
    title: str, text: str, entity, *, within_priority_window: bool = True,
) -> tuple[str, ...]:
    """Follow a historical campus lot only when the original names the target's role."""
    if _INSTITUTION_ENDED.search(title):
        return ()
    assigned = academic_procurement_role(entity, text)
    if not within_priority_window and not assigned:
        return ()
    awarded = (_INSTITUTION_AWARD.search(title)
               or ("结果公告" in title and _INSTITUTION_AWARD_BODY.search(text)))
    if awarded:
        return ("fulfillment",) if assigned else ()
    return ("outcome", "fulfillment")


def official_academic_lot_event(document, text, entity, parent, config):
    """A school purchase becomes a separate lot only with an explicit named use role."""
    identifiers = document.identifiers or {}
    scope = identifiers.get("academic_work_followup") or {}
    institutional = identifiers.get("institution_procurement") or {}
    if (scope.get("kind") not in {"project_procurement", "procurement_original", "paper_procurement"}
            and not institutional):
        return None
    anchor = institution_procurement_anchor(document, text, entity=entity, opportunity=parent, config=config,
                                            verified_campuses=scope.get("campus_roots", ()))
    if anchor is None:
        return None
    role = next((line.strip() for line in text.splitlines() if academic_procurement_role(entity, line)), "")
    if not role or len(role) > 400:
        return None
    event = _dated_notice_event(anchor, document, text, parent, include_scope=False)
    if event is None:
        return None
    _, proposal = event
    locator = "公告采购人和编号"
    fields = [anchor.buyer_quote, anchor.project_quote, *([anchor.lot_quote] if anchor.lot_quote else [])]
    indices = [(text.find(field), text.find(field) + len(field)) for field in fields]
    start, end = min(a for a, _ in indices), max(b for _, b in indices)
    if start >= 0 and end - start <= 400:
        proposal.quote, proposal.locator = text[start:end], locator
    excerpts = [(role, "公告使用或执行方字段")]
    if anchor.lot_quote and anchor.lot_quote not in proposal.quote:
        start = text.index(anchor.lot_quote)
        end = text.find("\n", start + len(anchor.lot_quote))
        if end >= 0:
            end = text.find("\n", end + 1)
        excerpts.append((text[start:end if end >= 0 else len(text)].strip(), "公告包号"))
    if proposal.judgment_key == "WIL-PROC-OPEN":
        deadlines = {day: line.strip() for line in text.splitlines() if 8 <= len(line.strip()) <= 400
                     if (day := util.extract_deadline(line))}
        if len(deadlines) != 1:
            return None
        deadline = next(iter(deadlines.values()))
        excerpts.append((deadline, "公告提交截止"))
    proposal.additional_citations = tuple(CitationExcerpt(quote, location) for quote, location in excerpts
                                          if quote not in proposal.quote)
    return event


def official_lot_event(document, text: str, entity, parent, *, cutoff: str = "", include_scope: bool = False):
    """Return an exact buyer/ref, a dated event, and a verifiable original quotation."""
    if document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT) or not text:
        return None
    if document.source_id == "S42":
        event = _cnbm_lot_event(document, text, cutoff)
        if event and include_scope:
            _retain_scope_citations(*event, text)
        return event
    anchor = notice_anchor(document, text, entity=entity, opportunity=parent)
    if anchor is None:
        return None
    normalize = lambda value: util.norm_for_match(str(value or "")).casefold()
    buyer = normalize(anchor.buyer)
    project_quote = ""
    if document.source_id == "S41":
        from ..tools.connectors.project_trace import project_in

        trace = (document.identifiers or {}).get("project_trace") or {}
        if (parent.opportunity_type != "project_research" or not trace.get("bound")
                or trace.get("evidence_topic") != "procurement" or trace.get("origin_document_id") != parent.origin_document_id
                or buyer != normalize(parent.execution_unit) or buyer != normalize(trace.get("subject"))):
            return None
        project_quote = next((line.strip() for line in text.splitlines() if 8 <= len(line.strip()) <= 400
                              and (NOTICE_SCOPE_FIELD.match(line.strip()) or normalize(anchor.title) in normalize(line))
                              and project_in(line, trace)), "")
        if not project_quote:
            return None
    legal_names = {normalize(name) for name in (
        entity.canonical_name, (entity.attrs or {}).get("legal_name"), parent.buyer,
    ) if name}
    if parent.opportunity_type == "site_research":
        sites = {normalize(name) for name in (parent.execution_unit, *parent.unit_aliases) if name}
        if not any(buyer == site or buyer == group + site for site in sites for group in legal_names):
            return None
    elif buyer not in legal_names and not project_quote:
        return None

    event = _dated_notice_event(anchor, document, text, parent, include_scope=include_scope)
    if event and project_quote:
        _, proposal = event
        if all(citation.quote != project_quote for citation in proposal.citations):
            proposal.additional_citations = (*proposal.additional_citations,
                                             CitationExcerpt(project_quote, "公告标的或工程名称字段"))
    return event


def _dated_notice_event(anchor, document, text, parent, *, include_scope):
    suffix = util.norm_text(anchor.title).rstrip(" .。)")
    key = next((name for name, pattern in _STAGES if re.search(rf"(?:{pattern})$", suffix)), None)
    if key is None:
        return None
    source_ref = util.nfkc(anchor.project_ref)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    quote = next((line for line in lines if source_ref in util.nfkc(line) and 8 <= len(line) <= 400), "")
    if not quote:
        return None
    proposal = ClaimProposal(
        judgment_key=key, dimension=Dimension.WILLINGNESS,
        fact=f"{anchor.buyer}，标包 {anchor.project_ref}。原件为《{anchor.title}》。",
        quote=quote, locator="公告项目编号所在段", document_id=document.document_id,
        source_id=document.source_id, applicable_unit=parent.execution_unit,
        fact_class="willingness.procurement_event",
    )
    if include_scope:
        _retain_scope_citations(anchor, proposal, text)
    return anchor, proposal


def _retain_scope_citations(anchor: ProcurementNoticeAnchor, proposal: ClaimProposal, text: str) -> None:
    if proposal.judgment_key not in {"WIL-PROC-OPEN", "WIL-PROC-INTENT"}:
        return
    buyer = re.search(
        rf"(?:招标人|采购人)[)）]?(?:名称)?\s*(?:为|[:：]|\n)\s*{re.escape(anchor.buyer)}"
        r"(?=[)）\s，。；,;]|$)", text,
    )
    purpose = next((line.strip() for line in text.splitlines() if NOTICE_SCOPE_FIELD.match(line.strip())
                    and 8 <= len(line.strip()) <= 400), "")
    candidates = ((buyer.group() if buyer else "", "公告采购人字段"),
                  (anchor.title, "公告标题"), (purpose, "公告标的或用途字段"))
    citations = []
    seen = {util.norm_for_match(proposal.quote)}
    for quote, locator in candidates:
        normalized = util.norm_for_match(quote)
        if 8 <= len(quote) <= 400 and normalized not in seen and util.find_quote(quote, text).found:
            citations.append(CitationExcerpt(quote, locator))
            seen.add(normalized)
    proposal.additional_citations = tuple(citations)


def _cnbm_lot_event(document, text: str, cutoff: str):
    from ..tools.connectors.cnbm_procurement import portal_notice_code

    ids = document.identifiers or {}
    buyer, reference = ids.get("buyer"), ids.get("project_ref")
    lines = text.splitlines()
    if (not buyer or not reference or buyer != ids.get("verified_project_subject") or not document.publish_date
            or portal_notice_code(document.url) != ids.get("notice_id") or f"采购人：{buyer}" not in lines):
        return None
    ref_lines = [index for index, line in enumerate(lines)
                 if line in (f"标段编号：{reference}", f"项目编号：{reference}")]
    if not ref_lines:
        return None
    quote = lines[ref_lines[0]]
    phase = ids.get("publisher_phase")
    key = None
    event_line = None
    reason = ""
    title = util.norm_text(document.title)
    title_is_present = util.norm_text(lines[0]) == title
    body_start = ref_lines[0] + 1
    ended = next((index for index in range(body_start, len(lines))
                  if _CNBM_TERMINATION_BODY.search(util.norm_text(lines[index]))), None)
    if title_is_present and _CNBM_TERMINATION_TITLE.search(title):
        key, event_line = "WIL-PROC-TERMINATED", 0
    elif ended is not None:
        key, event_line = "WIL-PROC-TERMINATED", ended
    elif title_is_present and _CNBM_CANDIDATE.search(title):
        key, event_line = "WIL-PROC-CLOSED-PENDING", 0
    elif phase in {"RESULT_ANNOUNCEMENT", "BID_ANNOUNCEMENT"}:
        awardee = next((index for index in range(body_start, len(lines))
                        if _CNBM_AWARDEE.match(util.norm_text(lines[index]))), None)
        if awardee is not None:
            key, event_line = "WIL-PROC-AWARDED", awardee
    elif phase == "PROCUREMENT_ANNOUNCEMENT":
        deadlines = [date for value in (ids.get("body_deadline"), ids.get("platform_deadline"))
                     if (date := util.iso_date(str(value or "")[:10]))]
        if len(deadlines) == 2 and cutoff and all(day < cutoff for day in deadlines):
            key = "WIL-PROC-CLOSED-PENDING"
            reason = "公开截止时间已过，尚未核得成交原件。"
        elif len(deadlines) == 2 and not ids.get("deadline_conflict") and cutoff and min(deadlines) > cutoff:
            key = "WIL-PROC-OPEN"
    if not key:
        return None
    locator = "公告采购人及标段编号段"
    if event_line is not None:
        ref_line = min(ref_lines, key=lambda index: abs(index - event_line))
        start, end = sorted((ref_line, event_line))
        quote = "\n".join(lines[start:end + 1])
        locator = f"公告第{start + 1}至{end + 1}行"
    anchor = ProcurementNoticeAnchor(buyer, reference, document.title, document.publish_date)
    proposal = ClaimProposal(judgment_key=key, dimension=Dimension.WILLINGNESS,
        fact=f"{buyer}，标包 {reference}。《{document.title}》。{reason}", quote=quote,
        locator=locator, document_id=document.document_id, source_id=document.source_id,
        applicable_unit=buyer, fact_class="willingness.procurement_event")
    return anchor, proposal

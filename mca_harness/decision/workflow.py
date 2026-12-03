"""Shared evidence gates for construction intent and laboratory needs."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Mapping, Sequence

from .. import util
from ..domain import (
    PROCUREMENT_DEADLINE_WINDOWS, AccessLevel, BusinessWorkflow, Claim, ClaimStatus, DocType,
    Opportunity, OpportunityScore, Support, Track, WindowStatus, WorkflowStep,
)
from ..evidence.procurement import NOTICE_SCOPE_FIELD
from ..tools.connectors.procurement import procurement_buyer_ref
from .pilot import build_pilot_plan


ACADEMIC_WORKFLOW_FLAG = "qualification.academic_evidence_workflow"
INDUSTRY_WORKFLOW_FLAG = "qualification.industry_evidence_workflow"
PARALLEL_WORKFLOW_FLAG = "qualification.parallel_evidence_workflow"
_WORKFLOW_FLAGS = {Track.ACADEMIC: ACADEMIC_WORKFLOW_FLAG, Track.INDUSTRY: INDUSTRY_WORKFLOW_FLAG}
_INTENT_FACTS = {"willingness.owned_task", "willingness.formal_active"}
INDUSTRY_CONSTRUCTION_FACTS = _INTENT_FACTS | {"willingness.timeline_hint"}
_PROCUREMENT_KEYS = {"WIL-PROC-INTENT", "WIL-PROC-OPEN"}
_PROCUREMENT_CLOSURES = {"WIL-PROC-AWARDED", "WIL-PROC-TERMINATED", "WIL-PROC-ACCEPTED", "WIL-PROC-OPERATIONAL"}
ORIGINAL_LEVELS = {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}
_INTENT_ACTION = re.compile(
    r"(?:拟|计划|将|正在|获批|批准|启动|决定|立项).{0,22}"
    r"(?:建|改造|扩容|升级|试点|采购|购置|集成|部署)|"
    r"(?:建设|改造|扩容|升级|试点|采购|购置)(?:意向|计划|任务|方案|项目|公告|征集)|"
    r"(?:需求|公开)征集|招标公告|招标采购|询价公告|采购标的|采购内容|"
    r"\b(?:tender|procurement|procure|construction plan|upgrade project)\b",
    re.I,
)
_ENDED_ACTION = re.compile(r"已(?:经|正式)?(?:建成|完成|中标|验收|投运|上线)|已购|终止|撤销|取消|暂停|暂缓|不再|拟不|暂无|未计划")
_INDUSTRY_INACTIVE = re.compile(r"(?:不|未|没有)(?:考虑|打算|计划)|无.{0,8}(?:建设|改造|扩建|采购)(?:意向|计划|安排)")
_CLOSED_LOOP = re.compile(r"(?:闭环.{0,8}实验|实验.{0,8}闭环|自动选点|主动学习|self.driving|closed.loop)", re.I)
_ISLAND = re.compile(r"实验岛|跨仪器联用|多仪器联动|制样.{0,18}(?:表征|测量|测试).{0,10}(?:联动|贯通|联用|集成)")
_SINGLE = re.compile(
    r"单机|单工序|自动(?:制样|进样|移液|送样)|样品(?:管理|转运|交接)|(?:报告|数据)(?:回写|接入|归集)|"
    r"(?:测量|分析|衍射|光谱|测试|检测)仪|显微镜|表征设备|\b(?:XRD|XRF|SEM|LIMS|ELN)\b",
    re.I,
)
_LAB_CONTEXT = re.compile(
    r"实验室|自主实验|实验岛|实验平台|化验室|表征|研发(?:实验|测试|验证)|配方(?:实验|小试|验证)|中试验证|"
    r"自动(?:制样|进样)|离线质检|样品(?:制备|检测|管理|登记|转运|交接)|批次(?:质控|质量检验|质检|复检|放行|追溯)|"
    r"\b(?:XRD|XRF|SEM|LIMS|ELN|laborator(?:y|ies)|lab)\b",
    re.I,
)
_INDUSTRY_STAGE_TARGETS = {
    "报告解析与签核": r"批次放行|电子签核|实验数据.{0,8}回填|质检报告|MES",
    "样品交接": r"收样|留样|样品.{0,8}追溯",
    "制样与前处理": r"配方.{0,8}(?:小试|验证|配料)|称配|小试配料",
    "候机与测量": r"批次质控|批次质检|质量检验|批次复检|来料检验|质检通道|离线质检",
}
_SCOPE_ORDER = ("", "单机或单环节", "实验岛", "全闭环")
_SINGLE_PROCESS_TARGETS = {
    "报告解析与签核": r"报告|签核|签批|数据(?:回写|接入|归集)|LIMS|ELN",
    "样品交接": r"样品(?:管理|转运|交接)|自动送样|条码|载具",
    "制样与前处理": r"制样|前处理|移液|分装|称量|脱气|清洗",
    "候机与测量": r"进样|测量|表征|测试|检测|衍射|光谱|显微镜|XRD|XRF|SEM",
}


def workflow_enabled(config: Any, track: Track | str) -> bool:
    flag = _WORKFLOW_FLAGS.get(track)
    get = getattr(getattr(config, "thresholds", None), "get", None)
    return bool(flag and callable(get) and get(flag, False))


def parallel_workflow_enabled(config: Any) -> bool:
    get = getattr(getattr(config, "thresholds", None), "get", None)
    return bool(callable(get) and get(PARALLEL_WORKFLOW_FLAG, False))


def execution_units(opportunity: Opportunity) -> set[str]:
    return {normalized for unit in (opportunity.execution_unit, *opportunity.unit_aliases)
            if (normalized := util.norm_for_match(unit or ""))}


def opportunity_claims(opportunity: Opportunity, claims: Sequence[Claim]) -> list[Claim]:
    return sorted((claim for claim in claims if claim.opportunity_id == opportunity.opportunity_id
                   and claim.run_id == opportunity.run_id and claim.entity_id == opportunity.entity_id),
                  key=lambda claim: claim.claim_id)


def bound_procurement(opportunity: Opportunity, claim: Claim) -> bool:
    passages = tuple(part.quote for part in claim.citations)
    if (claim.fact_class != "willingness.procurement_event"
            or not util.citations_match_project_ref(passages, opportunity.project_ref)):
        return False
    if opportunity.track != Track.INDUSTRY:
        return True
    if not opportunity.buyer:
        return False
    binding = procurement_buyer_ref("\n".join(passages))
    return bool(binding and all(util.norm_for_match(value).casefold() == util.norm_for_match(expected).casefold()
                                for value, expected in zip(binding, (opportunity.buyer, opportunity.project_ref))))


def _named_project_intent(opportunity: Opportunity, claim: Claim, *, strict: bool = False) -> bool:
    if opportunity.opportunity_type not in {"project_research", "procurement_lot"}:
        return True
    passages = tuple(part.quote for part in claim.citations)
    if util.citations_match_project_ref(passages, opportunity.project_ref):
        return True
    title = util.norm_for_match(opportunity.title).casefold()
    if strict and opportunity.opportunity_type == "project_research" and len(title) >= 12:
        from ..tools.connectors.project_trace import project_in

        return any(project_in(passage, {"titles": (opportunity.title,)}) for passage in passages)
    return (opportunity.opportunity_type == "project_research" and bool(title)
            and any(title in util.norm_for_match(passage).casefold() for passage in passages))


def scope_claims(
    opportunity: Opportunity, claims: Sequence[Claim], documents: Mapping[str, Any],
) -> list[Claim]:
    units = execution_units(opportunity)
    buyer = util.norm_for_match(opportunity.buyer or "")
    scoped = []
    for claim in claims:
        if not claim.claim_id or claim.document_id not in documents:
            continue
        unit = util.norm_for_match(claim.applicable_unit or "")
        if opportunity.track == Track.INDUSTRY:
            # A buying entity is not the executing laboratory. Its own lot can establish intent/window only.
            buyer_on_lot = (opportunity.opportunity_type == "procurement_lot" and buyer and unit == buyer
                            and bound_procurement(opportunity, claim))
            if claim.claim_scope == "unit" and (unit in units or buyer_on_lot):
                scoped.append(claim)
        elif claim.claim_scope in {"unit", "institution"} and unit in units:
            scoped.append(claim)
    return scoped


def accepted_scoped_originals(claims: Sequence[Claim], documents: Mapping[str, Any]) -> list[Claim]:
    return [claim for claim in claims if claim.status == ClaimStatus.ACCEPTED
            and getattr(documents.get(claim.document_id), "access_level", None) in ORIGINAL_LEVELS]


def execution_unit_in_original(opportunity: Opportunity, document: Any, claim: Claim) -> bool:
    original = (getattr(document, "title", "") or "", *(part.quote for part in claim.citations))
    units = execution_units(opportunity)
    for passage in original:
        normalized = util.norm_for_match(passage)
        for unit in units:
            if util.has_cjk(unit) and unit in normalized:
                return True
            if not util.has_cjk(unit) and re.search(rf"(?<![A-Za-z0-9]){re.escape(unit)}(?![A-Za-z0-9])", passage, re.I):
                return True
    return False


def _intent_scope(claim: Claim, *, industry: bool, procurement: bool) -> tuple[str, str] | None:
    """Use the scope literally attested by a current action in a cited segment."""
    scopes = []
    for citation in claim.citations:
        for clause in re.split(r"[。；;！？\n]", util.nfkc(citation.quote)):
            named_scope = industry and procurement and NOTICE_SCOPE_FIELD.match(clause)
            if (not _INTENT_ACTION.search(clause) and not named_scope) or _ENDED_ACTION.search(clause):
                continue
            if industry and (not _LAB_CONTEXT.search(clause) or _INDUSTRY_INACTIVE.search(clause)):
                continue
            if _CLOSED_LOOP.search(clause) and re.search(r"实验|制样|表征|\blab\b", clause, re.I):
                scopes.append(("全闭环", clause))
            elif _ISLAND.search(clause):
                scopes.append(("实验岛", clause))
            elif _SINGLE.search(clause) or (industry and any(
                re.search(pattern, clause, re.I) for pattern in _INDUSTRY_STAGE_TARGETS.values()
            )):
                scopes.append(("单机或单环节", clause))
            elif industry or re.search(r"实验室|实验平台|表征平台|\blab\b", clause, re.I):
                scopes.append(("", clause))
    return max(scopes, key=lambda item: _SCOPE_ORDER.index(item[0])) if scopes else None


def industry_construction_scope(opportunity: Opportunity, document: Any, claim: Any,
                                cutoff: str | date) -> tuple[str, str] | None:
    """Apply the same project, original, date and laboratory tests at every gate."""
    published = util.parse_date(getattr(document, "publish_date", None))
    as_of = util.parse_date(cutoff)
    if (getattr(document, "access_level", None) not in ORIGINAL_LEVELS or not published
            or (as_of and published > as_of) or not _named_project_intent(opportunity, claim, strict=True)):
        return None
    if (getattr(document, "identifiers", {}).get("candidate_scope") == "named_group_lead"
            and not execution_unit_in_original(opportunity, document, claim)):
        return None
    return _intent_scope(claim, industry=True, procurement=False)


def scoped_environmental_lab_funding(opportunity: Opportunity, claim: Any) -> bool:
    return (opportunity.opportunity_type == "project_research"
            and _named_project_intent(opportunity, claim, strict=True))


def academic_schoolwide_call(document: Any, original: str, claim: Any, entity: Any) -> bool:
    """A campus application round is background until a named team takes a role."""
    from ..evidence.procurement import academic_procurement_role

    excerpts = "\n".join(citation.quote for citation in claim.citations)
    context = f"{getattr(document, 'title', '')}\n{original[:9000]}\n{excerpts}"
    if (not re.search(r"立项申报|项目申报|申报材料|申报评审", context)
            or not re.search(r"面向(?:全校|学校)|请各(?:学院|单位)|组织本单位人员|全校(?:各|师生|人员)", context)):
        return False
    if entity is None:
        return True
    if academic_procurement_role(entity, excerpts):
        return False
    names = (getattr(entity, "canonical_name", ""), getattr(entity, "group_name", ""))
    own_action = r"\s*(?:团队|课题组)?(?:牵头|已申报|获批|作为(?:实施|建设|申报)单位|负责(?:建设|改造|试点))"
    return not any(name and re.search(rf"{re.escape(name)}{own_action}", excerpts) for name in names)


def academic_construction_background(document: Any, original: str, claim: Any, entity: Any) -> bool:
    if academic_schoolwide_call(document, original, claim, entity):
        return True
    return (_intent_scope(claim, industry=False, procurement=False) is None
            and any(re.search(r"(?:一流学科|双一流|学位点|专业建设|课程建设|学科建设名单)", citation.quote)
                    for citation in claim.citations))


def evaluate_intent_and_need(
    opportunity: Opportunity, claims: Sequence[Claim], scoped: Sequence[Claim], documents: Mapping[str, Any],
    score: OpportunityScore, *, association: WorkflowStep, waiting_intent: str, cutoff: str | date | None,
    scope_bound: bool | None = None,
) -> BusinessWorkflow:
    def workflow(intent: WorkflowStep, need: WorkflowStep, scope: str = "", pilot=None) -> BusinessWorkflow:
        return BusinessWorkflow(association, intent, need, scope, pilot, scope_bound=scope_bound)

    waiting_need = WorkflowStep("waiting", "可预研本机会的实际工序及接口，待核实建设范围后形成一期需求"
                                if scope_bound is not None else "先确认本机会的建设或改造意愿及范围")
    if association.status == "stopped":
        stopped = WorkflowStep("stopped", "本执行单元的机会已停止")
        return workflow(stopped, stopped)
    if scope_bound is None and association.status != "passed":
        return workflow(WorkflowStep("waiting", waiting_intent), waiting_need)

    industry = opportunity.track == Track.INDUSTRY
    accepted = [claim for claim in scoped if claim.status == ClaimStatus.ACCEPTED]
    support = [claim for claim in accepted if claim.support == Support.SUPPORT]
    window = opportunity.window_status
    bans = [claim for claim in claims if claim.status == ClaimStatus.ACCEPTED
            and claim.judgment_key == "COM-BLOCKED"]
    cancelled = [claim for claim in accepted if claim.support == Support.REBUTTAL
                 and claim.fact_class == "willingness.rebuttal_cancelled"
                 and (scope_bound is not False or bound_procurement(opportunity, claim))]
    if window.closed or cancelled or bans:
        closure = [claim for claim in support if claim.judgment_key in _PROCUREMENT_CLOSURES]
        ids = tuple(util.distinct_ordered(claim.claim_id for claim in [*cancelled, *bans, *closure]))
        intent = WorkflowStep("stopped", "已有取消、禁联或窗口终结依据，本机会停止推进", ids)
        return workflow(intent, WorkflowStep("stopped", "本机会已停止"))
    if scope_bound is False:
        intent = WorkflowStep("waiting", "可查具名建设和采购线索，主体或执行单元归属待核")
        return workflow(intent, waiting_need)
    conflicts = tuple(c.claim_id for c in scoped if c.status == ClaimStatus.CONFLICT
                      and c.dimension.value == "willingness")
    if conflicts:
        intent = WorkflowStep("pending", "建设意愿存在未解决的证据冲突", conflicts)
        return workflow(intent, waiting_need)

    relevant = []
    intent_facts = INDUSTRY_CONSTRUCTION_FACTS if industry else _INTENT_FACTS
    for claim in support:
        document = documents[claim.document_id]
        procurement = claim.judgment_key in _PROCUREMENT_KEYS and bound_procurement(opportunity, claim)
        if not procurement and (claim.fact_class not in intent_facts or ((industry or scope_bound is not None)
                and not _named_project_intent(opportunity, claim, strict=scope_bound is not None))):
            continue
        if (getattr(document, "access_level", None) not in ORIGINAL_LEVELS
                or (industry and procurement and getattr(document, "doc_type", None) != DocType.PROCUREMENT_NOTICE)):
            continue
        if industry and not procurement:
            scope_match = industry_construction_scope(opportunity, document, claim, cutoff)
        else:
            scope_match = _intent_scope(claim, industry=industry, procurement=procurement)
        if scope_match is not None:
            relevant.append((claim, *scope_match))

    scope = max((item[1] for item in relevant), key=_SCOPE_ORDER.index, default="")
    intent_ids = tuple(claim.claim_id for claim, level, _ in relevant if level == scope)
    deadline = util.deadline_state(opportunity.window_deadline, cutoff)
    if not relevant:
        intent = WorkflowStep("pending", "需补同一执行单元明确的实验建设、改造、试点或采购原件")
    elif not scope:
        intent = WorkflowStep("pending", "已有建设动作，具体标的和自动化范围仍待核", intent_ids)
    elif (window not in {WindowStatus.IN_RESEARCH, WindowStatus.INTENT, WindowStatus.OPEN_SOLICITATION}
          or (window in PROCUREMENT_DEADLINE_WINDOWS and deadline in {"expired", "due_today"})
          or (industry and window == WindowStatus.OPEN_SOLICITATION and deadline != "upcoming")):
        intent = WorkflowStep("pending", "已找到建设范围，当前窗口或截止后的结果仍待核", intent_ids)
    else:
        intent = WorkflowStep("passed", "已核同一机会的建设动作、范围及当前窗口", intent_ids)
    if intent.status != "passed":
        return workflow(intent, waiting_need, scope)

    pilot = build_pilot_plan(opportunity, accepted, score, intent_scope=scope)
    if pilot.stage == "桌面核查/人工流程":
        reason = ("建设意愿已核，需补同一单元的实际材料任务、瓶颈、集成和合规依据"
                  if scope_bound and association.status != "passed"
                  else "建设意愿已核，需补单一真实瓶颈、集成条件和合规依据")
        need = WorkflowStep("pending", reason,
                            pilot.claim_ids)
        return workflow(intent, need, scope)
    if scope == "单机或单环节":
        pattern = _SINGLE_PROCESS_TARGETS[pilot.process]
        if industry:
            pattern += "|" + _INDUSTRY_STAGE_TARGETS[pilot.process]
        if not any(re.search(pattern, clause, re.I) for _, level, clause in relevant if level == scope):
            need = WorkflowStep("pending", "已核瓶颈与建设标的的对应关系待核", pilot.claim_ids)
            return workflow(intent, need, scope)
    need = WorkflowStep("passed", "已在核实的建设范围内形成一期需求判断", pilot.claim_ids)
    return workflow(intent, need, scope, pilot)

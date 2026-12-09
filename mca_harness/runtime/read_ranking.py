"""Rank eligible search hits by the evidence they may return."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from .. import util
from ..config import Policy
from ..domain import Entity, ObservationItem, Opportunity, QueryTask, Track
from ..tools.connectors.academic_portal import campus_root, publisher_matches
from ..tools.connectors.procurement import labelled_lot_refs


# Reuse the existing questions. Each group describes what to look for before
# reading and carries no meaning for evidence acceptance.
_QUESTION_GROUPS = (
    ({"Q01", "Q08"}, {"project_record"},
     r"师资|教授|个人主页|研究团队|任职|企业登记|研发中心|中试基地|子公司|faculty|profile"),
    ({"Q02", "Q03", "Q10", "Q17", "Q18", "Q19", "Q20", "Q21", "Q22", "Q23"},
     {"paper", "patent", "facility_notice"},
     r"制备|表征|实测|样品|中试|实施例|实验方法|样品编号|methods?|synthesis|measurement|fabrication"),
    ({"Q04", "Q06", "Q11", "Q13", "Q24", "Q28", "Q29"}, {"facility_notice", "accreditation"},
     r"送样|上机|检测|预约|停机|复测|放行|交接|台账|招[聘收]|脚本|接口|数据导出|仪器型号|批次|样品|ELN|LIMS|sample|retest"),
    ({"Q05", "Q07", "Q12", "Q25", "Q27"}, {"project_record", "procurement_notice"},
     r"立项|获批|获资助|批准|专项|改造|建设|试点|中试|实验室|备案|环评|竣工|申请编号|grant|funding|construction"),
    ({"Q09"}, {"annual_report"}, r"年报|年度报告|合并营收|营业收入|研发费用|募投|annual report|revenue"),
    ({"Q14", "Q15", "Q16", "Q26", "Q30"}, {"procurement_notice", "project_record"},
     r"采购|征集|招标|询价|中标|成交|更正|终止|验收|标包|使用部门|procurement|tender|award"),
)
_QUESTIONS = {card: (types, re.compile(terms, re.I)) for cards, types, terms in _QUESTION_GROUPS for card in cards}
_WINDOW_QUESTIONS = {"Q12", "Q14", "Q15", "Q16", "Q26", "Q27", "Q30"}
_LIFECYCLE_NOTICE = re.compile(
    r"(?:终止|撤回|取消|废标|流标|更正|变更|延期|澄清|验收|中标|成交)(?:结果)?(?:公告|公示|通知)"
    r"|(?:中标|成交)候选人公示|合同(?:信息|公告|公示)"
    r"|\b(?:cancellation|corrigendum|amendment|award notice|contract award)\b",
    re.I,
)
_LIFECYCLE_PHASES = {"RESULT_ANNOUNCEMENT", "BID_ANNOUNCEMENT", "3C51", "3C52", "3C61"}


def _names(*values: object) -> set[str]:
    return {name for value in values if isinstance(value, (str, int)) and value
            and (name := util.norm_for_match(str(value)).casefold())}


def _mentions(names: set[str], text: str) -> bool:
    folded = util.norm_for_match(text).casefold()
    words = util.nfkc(text).casefold()
    if any(len(name) >= 2 and name in folded for name in names if util.has_cjk(name)):
        return True
    for name in names:
        if len(name) >= 3 and not util.has_cjk(name):
            pattern = r"[\s._,\-'’]*".join(map(re.escape, name))
            if re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", words):
                return True
    return False


def _scope_signal(opportunity: Opportunity, entity: Entity, item: ObservationItem, excerpt: str) -> str:
    ids = item.identifiers
    target = _names(entity.canonical_name, *entity.aliases, (entity.attrs or {}).get("legal_name"))
    unit = _names(opportunity.execution_unit, opportunity.site, opportunity.buyer,
                  opportunity.usage_department, *opportunity.unit_aliases)
    affiliation = _names(entity.primary_unit, opportunity.execution_unit, *opportunity.unit_aliases)
    if opportunity.track is Track.ACADEMIC:
        matched_unit = _names(ids.get("matched_institution"))
        if ids.get("author_affiliation_status") == "matched" and (not matched_unit or matched_unit & affiliation):
            return "author_and_unit"
        if matched_unit and not matched_unit & affiliation:
            return "other_unit"
        group = _names(entity.group_name) - affiliation
        if _mentions(group, excerpt) or (_mentions(target, excerpt) and _mentions(affiliation, excerpt)):
            return "named_target"
        return "unit_only" if _mentions(affiliation, excerpt) else "unspecified"

    executive_owner = _names(ids.get("execution_unit"))
    if executive_owner and not executive_owner & unit:
        return "other_unit"
    owner = executive_owner | _names(ids.get("buyer"), ids.get("usage_department"))
    if owner & unit:
        return "execution_unit"
    if owner and not (owner & target or _mentions(unit, excerpt)):
        return "other_unit"
    if _mentions(unit, excerpt) or (not opportunity.parent_opportunity_id and _mentions(target, excerpt)):
        return "named_target"
    return "unit_only" if _mentions(target, excerpt) else "unspecified"


@dataclass(frozen=True)
class ReadPreference:
    adjustment: float
    card_id: str
    scope: str
    question_match: str
    reference_match: str
    lifecycle_update: bool
    date_status: str

    def audit(self) -> dict:
        return {
            "card_id": self.card_id, "scope": self.scope, "question_match": self.question_match,
            "reference_match": self.reference_match, "lifecycle_update": self.lifecycle_update,
            "date_status": self.date_status, "priority_adjustment": self.adjustment,
        }


def read_preference(item: ObservationItem, expected_type: str, *, task: QueryTask,
                    opportunity: Opportunity, entity: Entity, cutoff: str) -> ReadPreference:
    """Adjust only the read order. Snippets and metadata remain unverified leads."""
    ids = item.identifiers
    excerpt = f"{item.title} {item.snippet}"
    scope = _scope_signal(opportunity, entity, item, excerpt)
    project_ref = opportunity.project_ref
    references = _names(ids.get("project_ref"), ids.get("parent_project_ref"), *util.procurement_project_refs(excerpt))
    project_match = bool(project_ref and (
        _names(project_ref) & references if references else util.citations_match_project_ref((excerpt,), project_ref)))
    lots = _names(ids.get("lot_ref"), ids.get("package_no"), *labelled_lot_refs(excerpt))
    lot_match = bool(_names(opportunity.lot_ref) & lots)
    lot_mismatch = bool(opportunity.lot_ref and lots and not lot_match)
    reference_match = ("other_project_or_lot" if lot_mismatch or (project_ref and references and not project_match)
                       else "same_project" if project_match else "unspecified")
    published = util.parse_date(item.publish_date)
    limit = util.parse_date(cutoff)
    date_status = "unknown" if not published else "after_cutoff" if limit and published > limit else "dated"

    types, terms = _QUESTIONS.get(task.card_id, ((), None))
    wanted = {term.casefold() for term in terms.findall(task.target_gap)} if terms else set()
    available = {term.casefold() for term in terms.findall(excerpt)} if terms else set()
    question_match = ("gap_term" if wanted & available else "document_type"
                      if item.doc_type in types or expected_type in types or available else "unspecified")
    lifecycle = bool(task.card_id in _WINDOW_QUESTIONS and (
        _LIFECYCLE_NOTICE.search(item.title) or str(ids.get("publisher_phase")) in _LIFECYCLE_PHASES
        or str(ids.get("trading_process")) in _LIFECYCLE_PHASES))
    relevant_scope = scope in {"author_and_unit", "execution_unit", "named_target"}

    if date_status == "after_cutoff" or reference_match == "other_project_or_lot" or scope == "other_unit":
        adjustment = 1.5
    elif question_match != "unspecified" and (relevant_scope or project_match):
        adjustment = -1.25 if question_match == "gap_term" else -0.8
        if date_status == "dated":
            adjustment -= 0.15
        if project_match and lifecycle and (not opportunity.lot_ref or lot_match):
            adjustment -= 0.55
    else:
        adjustment = 0.0
    return ReadPreference(round(adjustment, 2), task.card_id, scope, question_match, reference_match, lifecycle, date_status)


ReadCandidate = tuple[float, bool, int, ObservationItem, str]


def faculty_profile_rank(
    item: ObservationItem, entity: Entity, policy: Policy,
) -> tuple[bool, bool, bool, bool, bool, float, str]:
    """Rank directory hits using the subject and publisher fields already returned."""
    names = _names(entity.canonical_name, *entity.aliases)
    unit = entity.primary_unit or ""
    excerpt = f"{item.title} {item.snippet}"
    title_names = _names(*re.split(r"[-—–_|｜·:/：]", item.title))
    campus_match = bool(unit and campus_root(item.url, policy)
                        and publisher_matches(unit, "", publisher=item.publisher))
    return (
        not _mentions(names, excerpt),
        not campus_match,
        not _mentions(_names(unit), f"{item.publisher} {excerpt}"),
        not bool(names & title_names),
        not _mentions(_names(entity.material_direction), excerpt),
        item.rank if item.rank and item.rank > 0 else float("inf"),
        util.url_key(item.url) or item.url,
    )


def reorder_read_candidates(ordered: list[ReadCandidate], questions: Mapping[int, QueryTask], *,
                            entity: Entity, opportunity: Opportunity, cutoff: str
                            ) -> tuple[list[ReadCandidate], dict[tuple[int, str, str], ReadPreference]]:
    """Reorder ordinary slots and keep the dedicated entries in their legacy slots."""
    preferences = {}
    slots = []
    for position, (priority, _, index, item, expected_type) in enumerate(ordered):
        task = questions.get(index)
        if (task is None or task.card_id not in _QUESTIONS or priority == -2
                or (item.source_id == "S39" and item.identifiers.get("doi"))):
            continue
        preference = read_preference(item, expected_type, task=task, entity=entity,
                                     opportunity=opportunity, cutoff=cutoff)
        preferences[index, item.source_id, item.url] = preference
        slots.append((position, preference.adjustment))
    ranked = sorted(slots, key=lambda slot: (
        round(ordered[slot[0]][0] + slot[1], 2), ordered[slot[0]][1], ordered[slot[0]][0]))
    result = ordered.copy()
    for (target, _), (position, _) in zip(slots, ranked):
        result[target] = ordered[position]
    return result, preferences

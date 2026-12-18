"""Screen ordinary university search hits before allocating an original read."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .. import util
from ..config import Policy
from ..domain import (
    DocType,
    Entity,
    ObservationItem,
    Opportunity,
    QueryTask,
    ToolObservation,
    Track,
)
from ..tools.connectors.academic_portal import campus_root
from .candidate_review import campus_life_title, candidate_scope_allowed

KIND = "retrieval_relevance"
MAX_CANDIDATES = 5
SYSTEM = (
    "为同一研究机会和问题选择最值得回读的一份原件。候选数据是宿主提取的固定标签。"
    "优先具体实验活动、实验设施、真实的协作或运行线索，以及与问题用途匹配的主题。"
    "仅有学校署名、泛制度及行政词不能证明相关；实验设施联锁和实验室门禁可能相关。"
    '线索不足时返回 null，只输出 JSON {"selected": 候选编号或 null}。'
)

_THEMES = {
    "materials": re.compile(
        r"材料|合金|陶瓷|复合材料|电池|聚合物|薄膜|materials?|ceramic", re.IGNORECASE
    ),
    "methods": re.compile(
        r"表征|检测|力学|老化|疲劳|光谱|显微|电镜|衍射|characte?ri[sz]|microscop", re.IGNORECASE
    ),
    "workflow": re.compile(
        r"样品|试样|制样|上机|复测|进样|数据回传|制备|specimen|sample", re.IGNORECASE
    ),
    "facility": re.compile(
        r"仪器|平台|实验室|中试|实验中心|laborator|instrument|pilot plant", re.IGNORECASE
    ),
    "operations": re.compile(
        r"设备|联锁|门禁|验收|运行|改造|共享|试点|commission|interlock", re.IGNORECASE
    ),
    "collaboration": re.compile(
        r"合作|联合|课题组|团队|论文|合著|collaborat|co.author", re.IGNORECASE
    ),
    "procurement": re.compile(r"招标|采购|中标|成交|招采|预算|tender|procurement", re.IGNORECASE),
}
_GENERIC_ADMIN = re.compile(
    r"(?:管理系统|业务系统|办公系统).{0,12}(?:演示|培训)|"
    r"(?:安全|管理)(?:规定|守则|须知|制度)|(?:使用|登记|申请)(?:表格|表(?:$|[（(]))",
    re.IGNORECASE,
)
_LAB_ACCESS = re.compile(
    r"实验室.{0,12}(?:联锁|门禁)|(?:联锁|门禁).{0,12}实验室|"
    r"laborator\w*.{0,20}(?:interlock|access control)",
    re.IGNORECASE,
)
_EXPERIMENT = frozenset({"methods", "workflow"})


@dataclass(frozen=True)
class Relevance:
    """Local relevance signals suitable for an anonymous model payload."""

    verdict: str
    title_themes: tuple[str, ...]
    snippet_themes: tuple[str, ...]
    person: bool
    unit: bool
    exact_topic: bool


def _themes(value: str) -> tuple[str, ...]:
    return tuple(label for label, pattern in _THEMES.items() if pattern.search(value))


def _mentions(text: str, values: Sequence[str | None]) -> bool:
    for value in values:
        if not value or len(value.strip()) < 2:
            continue
        normalized = util.nfkc(value).strip()
        pattern = rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])"
        if re.search(pattern, text, re.IGNORECASE):
            return True
    return False


def assess_candidate(
    item: ObservationItem,
    observation: ToolObservation,
    search: QueryTask | None,
    opportunity: Opportunity,
    entity: Entity,
    policy: Policy,
    *,
    connector: str,
) -> Relevance | None:
    """Classify ordinary same-opportunity campus hits without giving them evidence status."""
    if (
        search is None
        or opportunity.track is not Track.ACADEMIC
        or not candidate_scope_allowed(opportunity)
        or entity.entity_id != opportunity.entity_id
        or entity.run_id != opportunity.run_id
        or search.run_id != observation.run_id
        or search.run_id != opportunity.run_id
        or search.opportunity_id != observation.opportunity_id
        or search.opportunity_id != opportunity.opportunity_id
        or search.task_id != observation.task_id
        or search.tool != "search_records"
        or observation.tool != search.tool
        or not observation.status.usable
        or item.source_id not in search.sources
        or connector not in {"bocha", "http_html", "web_discovery"}
        or item.doc_type not in {DocType.NEWS, DocType.OTHER, DocType.PROCUREMENT_NOTICE}
        or not campus_root(item.url, policy)
        or item.identifiers.get("candidate_scope") not in (None, "", "institution_lead")
        or any(
            item.identifiers.get(key)
            for key in (
                "discovery_route",
                "grant_reference",
                "doi",
                "notice_id",
                "project_ref",
                "lot_ref",
                "funding_program",
            )
        )
        or any(
            search.params.get(key)
            for key in (
                "evidence_followup",
                "experiment_probe",
                "academic_discovery",
                "project_seed_document_id",
                "project_evidence_topic",
                "procurement_scope",
            )
        )
        or (search.params.get("filters") or {}).get("origin_document_id")
    ):
        return None
    title = util.nfkc(item.title[:400])
    snippet = util.nfkc(item.snippet[:1200])
    text = f"{title} {snippet}"
    title_themes = _themes(title)
    snippet_themes = _themes(snippet)
    themes = set(title_themes + snippet_themes)
    person = _mentions(text, (entity.canonical_name, *entity.aliases))
    unit = _mentions(text, (entity.primary_unit, entity.group_name))
    exact_topic = _mentions(text, (entity.material_direction,))
    lab_access = bool(_LAB_ACCESS.search(title))
    concrete = bool(
        exact_topic
        or themes & _EXPERIMENT
        or lab_access
        or ("collaboration" in themes and (person or "materials" in themes))
    )
    campus_context = campus_life_title(title)
    general_admin = _GENERIC_ADMIN.search(title) and not person and not exact_topic
    if not concrete and (campus_context or general_admin):
        verdict = "unrelated"
    elif concrete and (person or exact_topic or lab_access):
        verdict = "strong"
    else:
        verdict = "ambiguous"
    return Relevance(verdict, title_themes, snippet_themes, person, unit, exact_topic)


def review_payload(search: QueryTask, candidates: Sequence[Relevance]) -> str:
    """Project each numbered hit and question onto fixed labels and booleans."""
    question = f"{search.target_gap[:300]} {str(search.params.get('query') or '')[:300]}"
    return util.canonical_json(
        {
            "question_themes": _themes(question),
            "candidates": [
                {
                    "number": number,
                    "title_themes": candidate.title_themes,
                    "snippet_themes": candidate.snippet_themes,
                    "person_mentioned": candidate.person,
                    "unit_mentioned": candidate.unit,
                    "exact_material_topic": candidate.exact_topic,
                }
                for number, candidate in enumerate(candidates, 1)
            ],
        }
    )

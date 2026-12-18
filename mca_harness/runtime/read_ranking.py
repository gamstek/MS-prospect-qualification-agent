"""Rank eligible search hits by the evidence they may return."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace

from .. import util
from ..config import Policy, Thresholds
from ..domain import Entity, ObservationItem, Opportunity, QueryTask, Track
from ..tools.connectors.academic_portal import campus_root, publisher_matches
from ..tools.connectors.procurement import labelled_lot_refs
from .cross_encoder import MAX_PAIRS, local_cross_encoder, reranker_enabled
from .hybrid_retrieval import HybridScore, score_hybrid
from .local_embedding import local_embedding

_LOG = logging.getLogger(__name__)

# Reuse the existing questions. Each group describes what to look for before
# reading and carries no meaning for evidence acceptance.
_QUESTION_GROUPS = (
    (
        {"Q01", "Q08"},
        {"project_record"},
        r"师资|教授|个人主页|研究团队|任职|企业登记|研发中心|中试基地|子公司|faculty|profile",
    ),
    (
        {"Q02", "Q03", "Q10", "Q17", "Q18", "Q19", "Q20", "Q21", "Q22", "Q23"},
        {"paper", "patent", "facility_notice"},
        r"制备|表征|实测|样品|中试|实施例|实验方法|样品编号|methods?|synthesis|measurement|fabrication",
    ),
    (
        {"Q04", "Q06", "Q11", "Q13", "Q24", "Q28", "Q29"},
        {"facility_notice", "accreditation"},
        r"送样|上机|检测|预约|停机|复测|放行|交接|台账|招[聘收]|脚本|接口|数据导出|仪器型号|批次|样品|ELN|LIMS|sample|retest",
    ),
    (
        {"Q05", "Q07", "Q12", "Q25", "Q27"},
        {"project_record", "procurement_notice"},
        (
            r"立项|获批|获资助|批准|专项|改造|建设|试点|中试|实验室|备案|环评|竣工|申请编号|"
            r"grant|funding|construction"
        ),
    ),
    (
        {"Q09"},
        {"annual_report"},
        r"年报|年度报告|合并营收|营业收入|研发费用|募投|annual report|revenue",
    ),
    (
        {"Q14", "Q15", "Q16", "Q26", "Q30"},
        {"procurement_notice", "project_record"},
        r"采购|征集|招标|询价|中标|成交|更正|终止|验收|标包|使用部门|procurement|tender|award",
    ),
)
_QUESTIONS = {
    card: (types, re.compile(terms, re.IGNORECASE))
    for cards, types, terms in _QUESTION_GROUPS
    for card in cards
}
_WINDOW_QUESTIONS = {"Q12", "Q14", "Q15", "Q16", "Q26", "Q27", "Q30"}
_LIFECYCLE_NOTICE = re.compile(
    r"(?:终止|撤回|取消|废标|流标|更正|变更|延期|澄清|验收|中标|成交)(?:结果)?(?:公告|公示|通知)"
    r"|(?:中标|成交)候选人公示|合同(?:信息|公告|公示)"
    r"|\b(?:cancellation|corrigendum|amendment|award notice|contract award)\b",
    re.IGNORECASE,
)
_LIFECYCLE_PHASES = {"RESULT_ANNOUNCEMENT", "BID_ANNOUNCEMENT", "3C51", "3C52", "3C61"}

# Concrete fields distinguish, for example, a booking policy from a sample log.
# A match is a reason to read the candidate, never a finding about the subject.
_GAP_FIELDS = {
    "Q05": r"立项名单|批准号|项目负责人|负责人|依托单位|执行期|资助金额|核定经费|设备费|"
    r"专项拨款|设备预算|批准金额|资助期限|grant award",
    "Q14": r"招标公告|采购公告|询价公告|磋商公告|招标文件|采购文件|需求征集|参数征询|"
    r"投标截止|响应截止|采购预算|采购人|招标编号|项目编号|tender notice",
    "Q24": r"接口手册|SDK|只读|数据导出|导出格式|审计|留存|权限|驻留|本地部署|联锁|"
    r"使用协议|部署记录|OPC UA|on-premises",
    "Q27": r"立项批复|立项通知|已立项|已启动|建设方案|改造方案|试点任务|技改批复|"
    r"建设期|责任单位|专项资金|任务书|试点期限|开工公告",
    "Q28": r"运行记录|运行台账|上机记录|送样记录|交接记录|样品积压|排队时间|"
    r"复测批|复测记录|放行时间|放行等待|周转时间|检测批次|turnaround|retest log",
    "Q29": r"在用|实际使用|已部署|联调记录|上机记录|交接记录|运行记录|设备台账|"
    r"仪器型号|软件版本|样品载具|导出权限|状态查询|现场权限|验收记录|installed equipment",
}
_FIELDS = {card: re.compile(pattern, re.IGNORECASE) for card, pattern in _GAP_FIELDS.items()}
_ORIGINAL_TYPES = {
    "Q05": {"project_record"},
    "Q14": {"procurement_notice"},
    "Q24": {"product_manual", "facility_notice"},
    "Q27": {"project_record"},
    "Q28": {"facility_notice"},
    "Q29": {"facility_notice"},
}
_INDIRECT = {
    "Q05": r"申报指南|征求意见|拟立项|申报通知|项目指南|论文致谢",
    "Q14": r"采购意向|拟采购|意向公开",
    "Q24": r"宣传册|产品介绍|标准解读",
    "Q27": r"发展规划|远景规划|拟立项|申报指南",
    "Q28": r"预约须知|预约规则|服务承诺|服务时限|收费标准|预约指南",
    "Q29": r"招标|拟供|拟采购|技术规格|产品手册|产品介绍|采购需求",
}
_DEADLINE = re.compile(
    r"(?:投标|响应|报价|递交|提交)(?:文件)?截止(?:日期|时间)?\s*[:：]?\s*"
    r"(\d{4}[-./年]\d{1,2}[-./月]\d{1,2}日?)"
)
_GRANT_NUMBER = re.compile(r"(?:批准号|基金编号|项目批准号)\s*[:：]?\s*([A-Za-z0-9_/-]{4,})")
_DEFAULT_WINDOWS = Thresholds("", {})


def _names(*values: object) -> set[str]:
    return {
        name
        for value in values
        if isinstance(value, (str, int))
        and value
        and (name := util.norm_for_match(str(value)).casefold())
    }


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


def _scope_signal(
    opportunity: Opportunity,
    entity: Entity,
    item: ObservationItem,
    excerpt: str,
    *,
    focused: bool = False,
) -> str:
    ids = item.identifiers
    target = _names(entity.canonical_name, *entity.aliases, (entity.attrs or {}).get("legal_name"))
    unit = _names(
        opportunity.execution_unit,
        opportunity.site,
        opportunity.buyer,
        opportunity.usage_department,
        *opportunity.unit_aliases,
    )
    affiliation = _names(entity.primary_unit, opportunity.execution_unit, *opportunity.unit_aliases)
    if opportunity.track is Track.ACADEMIC:
        matched_unit = _names(ids.get("matched_institution"))
        group = _names(entity.group_name) - affiliation
        if focused:
            if ids.get("author_affiliation_status") in ("mismatch", "mismatched"):
                return "other_unit"
            if _names(ids.get("execution_unit")) - affiliation - _names(entity.group_name):
                return "other_unit"
            if _names(ids.get("buyer")) - affiliation - _names(opportunity.buyer):
                return "other_unit"
            if group and _names(ids.get("group_name")) - group:
                return "other_unit"
        if ids.get("author_affiliation_status") == "matched" and (
            not matched_unit or matched_unit & affiliation
        ):
            return "author_and_unit"
        if matched_unit and not matched_unit & affiliation:
            return "other_unit"
        if focused:
            named = _mentions(group | target, excerpt) or bool(
                group & _names(ids.get("group_name"))
            )
            units = matched_unit | _names(ids.get("execution_unit"), ids.get("buyer"))
            if units & affiliation or _mentions(affiliation, excerpt):
                return "named_target" if named else "unit_only"
            return "unspecified"
        if _mentions(group, excerpt) or (
            _mentions(target, excerpt) and _mentions(affiliation, excerpt)
        ):
            return "named_target"
        return "unit_only" if _mentions(affiliation, excerpt) else "unspecified"

    if focused:
        for field in ("site", "usage_department", "buyer"):
            expected = _names(getattr(opportunity, field))
            if field == "buyer" and not expected:
                expected = target | unit
            if expected and _names(ids.get(field)) - expected - _names(*opportunity.unit_aliases):
                return "other_unit"
        # A group buyer shared by several plants cannot identify a specific plant.
        site = _names(opportunity.site) - target
        local = site or (_names(opportunity.execution_unit, *opportunity.unit_aliases) - target)
        local = local or (_names(opportunity.usage_department) - target)
        owner = _names(ids.get("execution_unit"), ids.get("candidate_execution_unit"))
        if (owner | _names(ids.get("site"))) - unit - target:
            return "other_unit"
        if local:
            if local & (owner | _names(ids.get("site"), ids.get("usage_department"))):
                return "execution_unit"
            if _mentions(local, excerpt):
                return "named_target"
            return "unit_only" if _mentions(target, excerpt) or owner else "unspecified"
    executive_owner = _names(ids.get("execution_unit"))
    if executive_owner and not executive_owner & unit:
        return "other_unit"
    owner = executive_owner | _names(ids.get("buyer"), ids.get("usage_department"))
    if owner & unit:
        return "execution_unit"
    if owner and not (owner & target or _mentions(unit, excerpt)):
        return "other_unit"
    if _mentions(unit, excerpt) or (
        not opportunity.parent_opportunity_id and _mentions(target, excerpt)
    ):
        return "named_target"
    return "unit_only" if _mentions(target, excerpt) else "unspecified"


def _date_status(
    item: ObservationItem,
    card: str,
    cutoff: str,
    thresholds: Thresholds,
    excerpt: str,
    lifecycle: bool,
) -> str:
    """Estimate freshness for selection only. Verification uses the actual fact class."""
    published = util.parse_date(item.publish_date)
    limit = util.parse_date(cutoff)
    if limit and published and published > limit:
        return "after_cutoff"
    if limit and card in _FIELDS:
        months = (
            thresholds.project_window_months
            if card in {"Q05", "Q14", "Q27"}
            else thresholds.default_window_months
        )
        if published and not util.in_window(published, limit, months):
            return "outside_window"
        # A correction can supersede an old deadline, even after bidding closes.
        if card == "Q14" and not lifecycle:
            keys = (
                "deadline",
                "bid_deadline",
                "window_deadline",
                "body_deadline",
                "platform_deadline",
            )
            dates = _DEADLINE.findall(excerpt) + [item.identifiers.get(key) for key in keys]
            deadlines = {day for value in dates if (day := util.parse_date(value))}
            if deadlines and max(deadlines) < limit:
                return "expired"
            if published and len(deadlines) == 1 and min(deadlines) > limit:
                return "future_deadline"
    return "dated" if published else "unknown"


def _gap_signal(item: ObservationItem, task: QueryTask, excerpt: str, lifecycle: bool) -> str:
    """Describe the most specific lead without consulting claims or archived outcomes."""
    card = task.card_id
    if card not in _FIELDS:
        return ""
    if item.identifiers.get("read_access") == "domain_restricted":
        return "restricted"
    if (
        item.doc_type in {"standard", "job_post"}
        or (card == "Q29" and item.doc_type in {"product_manual", "procurement_notice"})
        or (card == "Q05" and item.doc_type == "paper")
        or re.search(r"转载|新闻汇总|公告汇总|索引页|搜索结果|新闻报道|解读", item.title)
    ):
        return "indirect"
    if lifecycle:
        return "lifecycle"
    if re.search(_INDIRECT[card], item.title):
        return "indirect"
    fields = _FIELDS[card]
    found = {term.casefold() for term in fields.findall(excerpt)}
    if not found:
        return ""
    if found.intersection(term.casefold() for term in fields.findall(task.target_gap)):
        return "requested_field"
    return "specific_field"


def _reference_signal(
    item: ObservationItem,
    task: QueryTask,
    opportunity: Opportunity,
    excerpt: str,
    *,
    strict_scope: bool = False,
) -> tuple[str, bool]:
    """Return a project match label and whether the requested lot is resolved."""
    ids = item.identifiers
    focused = strict_scope or task.card_id in _FIELDS
    filters = (task.params.get("filters") or {}) if focused else {}
    project_ref = opportunity.project_ref or filters.get("project_ref")
    lot_ref = opportunity.lot_ref or filters.get("lot_ref")
    references = _names(ids.get("project_ref"), *util.procurement_project_refs(excerpt))
    if not focused or not references:
        references.update(_names(ids.get("parent_project_ref")))
    if task.card_id == "Q05":
        project_ref = project_ref or filters.get("verified_grant_reference")
        references.update(_names(*_GRANT_NUMBER.findall(excerpt)))
        # Discovery may copy the query's grant number onto unrelated search hits.
        if ids.get("grant_reference_in_snippet") is not False:
            references.update(_names(ids.get("grant_reference")))
    lots = _names(ids.get("lot_ref"), ids.get("package_no"), *labelled_lot_refs(excerpt))
    lot_match = bool(_names(lot_ref) & lots)
    if lot_ref and lots and (not lot_match or focused and len(lots) > 1):
        return "other_project_or_lot", False
    project = _names(project_ref)
    lot_resolved = not lot_ref or lot_match
    if not project:
        if task.card_id in {"Q05", "Q14", "Q27"} and len(references) == 1:
            return "candidate_reference", lot_resolved
        return "unspecified", lot_resolved
    if references:
        matches = project == references if focused else bool(project & references)
        return ("same_project" if matches else "other_project_or_lot"), lot_resolved
    if util.citations_match_project_ref((excerpt,), str(project_ref)):
        return "same_project", lot_resolved
    return "unspecified", lot_resolved


@dataclass(frozen=True)
class ReadPreference:
    adjustment: float
    card_id: str
    scope: str
    question_match: str
    reference_match: str
    lifecycle_update: bool
    date_status: str
    gap_signal: str = ""
    hybrid: HybridScore | None = None
    hybrid_boost: float = 0.0
    hybrid_skip_reason: str = ""
    reranker_status: str = ""
    reranker_logit: float | None = None

    def audit(self) -> dict[str, str | bool | float]:
        audit: dict[str, str | bool | float] = {
            "card_id": self.card_id,
            "scope": self.scope,
            "question_match": self.question_match,
            "reference_match": self.reference_match,
            "lifecycle_update": self.lifecycle_update,
            "date_status": self.date_status,
            "priority_adjustment": self.adjustment,
            **({"gap_signal": self.gap_signal} if self.gap_signal else {}),
        }
        if self.hybrid_skip_reason:
            audit["hybrid_skip_reason"] = self.hybrid_skip_reason
        if self.reranker_status:
            audit["reranker_status"] = self.reranker_status
        if self.reranker_logit is not None:
            audit["reranker_logit"] = round(self.reranker_logit, 6)
        if score := self.hybrid:
            audit.update(
                bm25_score=score.bm25,
                text_cosine=round(score.text_cosine, 8),
                concept_cosine=round(score.concept_cosine, 8),
                matched_concepts=",".join(score.matched_concepts),
                vector_similarity=score.vector_similarity,
                bm25_rank=score.bm25_rank or 0,
                vector_rank=score.vector_rank or 0,
                rrf_score=round(score.rrf_score, 8),
                embedding_status=score.embedding_status,
                hybrid_boost=self.hybrid_boost,
                combined_adjustment=round(self.adjustment - self.hybrid_boost, 2),
            )
            if score.embedding_cosine is not None:
                audit["embedding_cosine"] = round(score.embedding_cosine, 8)
        return audit


def read_preference(
    item: ObservationItem,
    expected_type: str,
    *,
    task: QueryTask,
    opportunity: Opportunity,
    entity: Entity,
    cutoff: str,
    thresholds: Thresholds = _DEFAULT_WINDOWS,
) -> ReadPreference:
    """Estimate the value of reading one already eligible lead.

    Args:
        item: Search hit. Its snippet and metadata are unverified.
        expected_type: The existing reader route's document type.
        task: Search task supplying the card and the requested evidence.
        opportunity: Current execution unit, project and lot boundaries.
        entity: Subject and aliases for this opportunity.
        cutoff: Run cutoff date.
        thresholds: Frozen time windows, or defaults for historical callers.

    Returns:
        An auditable adjustment to the route priority. Lower sorts earlier.
    """
    ids = item.identifiers
    excerpt = f"{item.title} {item.snippet}"
    focused = task.card_id in _FIELDS
    scope = _scope_signal(opportunity, entity, item, excerpt, focused=focused)
    reference_match, lot_resolved = _reference_signal(item, task, opportunity, excerpt)
    project_match = reference_match == "same_project"
    types, terms = _QUESTIONS.get(task.card_id, ((), None))
    wanted = {term.casefold() for term in terms.findall(task.target_gap)} if terms else set()
    available = {term.casefold() for term in terms.findall(excerpt)} if terms else set()
    question_match = (
        "gap_term"
        if wanted & available
        else "document_type"
        if item.doc_type in types or expected_type in types or available
        else "unspecified"
    )
    lifecycle = bool(
        task.card_id in _WINDOW_QUESTIONS
        and (
            _LIFECYCLE_NOTICE.search(item.title)
            or str(ids.get("publisher_phase")) in _LIFECYCLE_PHASES
            or str(ids.get("trading_process")) in _LIFECYCLE_PHASES
        )
    )
    relevant_scope = scope in {"author_and_unit", "execution_unit", "named_target"}
    date_status = _date_status(item, task.card_id, cutoff, thresholds, excerpt, lifecycle)
    signal = _gap_signal(item, task, excerpt, lifecycle)
    original_type = item.doc_type in _ORIGINAL_TYPES.get(task.card_id, ())
    if signal == "requested_field":
        question_match = "gap_term"
    elif question_match == "unspecified" and (
        original_type or signal in {"specific_field", "lifecycle"}
    ):
        question_match = "document_type"

    if (
        date_status in {"after_cutoff", "expired", "outside_window"}
        or reference_match == "other_project_or_lot"
        or scope == "other_unit"
        or signal == "restricted"
    ):
        adjustment = 1.5
    elif signal == "indirect":
        adjustment = 0.5
    elif question_match != "unspecified" and (relevant_scope or project_match):
        adjustment = -1.25 if question_match == "gap_term" else -0.8
        if date_status == "future_deadline":
            adjustment -= 0.45
        elif date_status == "dated":
            adjustment -= 0.15
        if focused:
            if signal:
                adjustment -= 0.85
            if original_type:
                adjustment -= 0.25
            if project_match and lot_resolved:
                adjustment -= 0.75
            elif reference_match == "candidate_reference" and lot_resolved:
                adjustment -= 0.2
            if not relevant_scope or not lot_resolved:
                adjustment = max(adjustment, -0.6)
        if project_match and lifecycle and lot_resolved:
            adjustment -= 0.55
    elif (
        task.card_id == "Q14"
        and scope == "unit_only"
        and original_type
        and signal
        and opportunity.track is Track.ACADEMIC
    ):
        # A campus procurement office can supply a pointer, but not team attribution.
        adjustment = -0.35
    else:
        adjustment = 0.0
    return ReadPreference(
        round(adjustment, 2),
        task.card_id,
        scope,
        question_match,
        reference_match,
        lifecycle,
        date_status,
        signal,
    )


ReadCandidate = tuple[float, bool, int, ObservationItem, str]


def _hybrid_guard(
    candidate: ReadCandidate,
    preference: ReadPreference,
    task: QueryTask,
    entity: Entity,
    opportunity: Opportunity,
) -> str:
    _, outside_window, _, item, _ = candidate
    if outside_window or preference.date_status in {"after_cutoff", "expired", "outside_window"}:
        return "time_window"
    if (
        item.identifiers.get("read_access") == "domain_restricted"
        or preference.gap_signal in {"restricted", "indirect"}
    ):
        return "restricted_or_indirect"
    excerpt = f"{item.title} {item.snippet}"
    if not (item.snippet or "").strip() and item.title.strip().casefold() in {
        "", "通知", "公告", "公示", "新闻", "动态", "详情",
        "notice", "announcement", "news", "details",
    }:
        return "uninformative"
    if opportunity.track is Track.ACADEMIC:
        author = _names(item.identifiers.get("matched_author_name"))
        if author and not author & _names(entity.canonical_name, *entity.aliases):
            return "other_author"
    if (
        preference.scope == "other_unit"
        or task.card_id not in _FIELDS
        and _scope_signal(opportunity, entity, item, excerpt, focused=True) == "other_unit"
    ):
        return "other_unit"
    reference, lot_resolved = _reference_signal(
        item, task, opportunity, excerpt, strict_scope=True
    )
    if reference == "other_project_or_lot" or not lot_resolved:
        return "project_or_lot"
    return ""


def faculty_profile_rank(
    item: ObservationItem,
    entity: Entity,
    policy: Policy,
) -> tuple[bool, bool, bool, bool, bool, float, str]:
    """Rank directory hits using the subject and publisher fields already returned."""
    names = _names(entity.canonical_name, *entity.aliases)
    unit = entity.primary_unit or ""
    excerpt = f"{item.title} {item.snippet}"
    title_names = _names(*re.split(r"[-—–_|｜·:/：]", item.title))
    campus_match = bool(
        unit
        and campus_root(item.url, policy)
        and publisher_matches(unit, "", publisher=item.publisher)
    )
    return (
        not _mentions(names, excerpt),
        not campus_match,
        not _mentions(_names(unit), f"{item.publisher} {excerpt}"),
        not bool(names & title_names),
        not _mentions(_names(entity.material_direction), excerpt),
        item.rank if item.rank and item.rank > 0 else float("inf"),
        util.url_key(item.url) or item.url,
    )


def _rerank_shortlist(
    ordered: list[ReadCandidate],
    ranked: list[int],
    slots: dict[int, ReadPreference],
    questions: Mapping[int, QueryTask],
    opportunity: Opportunity,
) -> None:
    """Resort shortlisted positions within equal-rule groups of the same search task."""
    pools: dict[int, list[int]] = {}
    for offset, position in enumerate(ranked):
        _, _, index, item, _ = ordered[position]
        task = questions[index]
        pref = slots[position]
        if (
            pref.hybrid is None
            or pref.lifecycle_update
            or task.opportunity_id != opportunity.opportunity_id
            or task.run_id != opportunity.run_id
            or item.identifiers.get("discovery_route") == "official_faculty_directory"
        ):
            continue
        if len(pool := pools.setdefault(index, [])) < MAX_PAIRS:
            pool.append(offset)

    for index, pool in pools.items():
        groups: dict[tuple[float, float, str, str, str, str, str, str], list[int]] = {}
        for offset in pool:
            position = ranked[offset]
            preference = slots[position]
            key = (
                ordered[position][0],
                preference.adjustment,
                ordered[position][4],
                preference.scope,
                preference.reference_match,
                preference.date_status,
                preference.question_match,
                preference.gap_signal,
            )
            groups.setdefault(key, []).append(offset)
        peer_groups = [group for group in groups.values() if len(group) >= 2]
        offsets = [offset for group in peer_groups for offset in group]
        if not offsets:
            continue
        positions = [ranked[offset] for offset in offsets]
        scorer = local_cross_encoder()
        status = "unavailable"
        if scorer is not None:
            items = [ordered[position][3] for position in positions]
            try:
                values = [
                    float(value)
                    for value in scorer(
                        questions[index].target_gap,
                        [f"{item.title} {item.snippet}" for item in items],
                    )
                ]
                if len(values) != len(positions) or not all(map(math.isfinite, values)):
                    raise ValueError("invalid reranker scores")
            except Exception as exc:  # noqa: BLE001 - optional backend failure preserves order.
                _LOG.warning(
                    "Read reranker failed (%s), retaining hybrid order", type(exc).__name__
                )
                status = "fallback_hybrid"
            else:
                scores = dict(zip(positions, values, strict=True))
                for group in peer_groups:
                    peers = sorted(
                        (ranked[offset] for offset in group), key=scores.__getitem__, reverse=True
                    )
                    for offset, position in zip(group, peers, strict=True):
                        ranked[offset] = position
                for position, score in scores.items():
                    slots[position] = replace(
                        slots[position], reranker_status="scored", reranker_logit=score
                    )
                continue
        for position in positions:
            slots[position] = replace(slots[position], reranker_status=status)


def reorder_read_candidates(
    ordered: list[ReadCandidate],
    questions: Mapping[int, QueryTask],
    *,
    entity: Entity,
    opportunity: Opportunity,
    cutoff: str,
    thresholds: Thresholds = _DEFAULT_WINDOWS,
    use_local_embedding: bool = False,
) -> tuple[list[ReadCandidate], dict[tuple[int, str, str], ReadPreference]]:
    """Reorder ordinary slots and keep the dedicated entries in their legacy slots."""
    preferences: dict[tuple[int, str, str], ReadPreference] = {}
    slots: dict[int, ReadPreference] = {}
    pools: dict[int, list[int]] = {}
    for position, (priority, _, index, item, expected_type) in enumerate(ordered):
        task = questions.get(index)
        if (
            task is None
            or task.card_id not in _QUESTIONS
            or priority == -2
            or (item.source_id == "S39" and item.identifiers.get("doi"))
        ):
            continue
        preference = read_preference(
            item,
            expected_type,
            task=task,
            entity=entity,
            opportunity=opportunity,
            cutoff=cutoff,
            thresholds=thresholds,
        )
        reason = _hybrid_guard(ordered[position], preference, task, entity, opportunity)
        slots[position] = replace(preference, hybrid_skip_reason=reason) if reason else preference
        if not reason:
            pools.setdefault(index, []).append(position)

    for index, positions in pools.items():
        query = questions[index].target_gap
        if len(positions) < 2 or not query.strip():
            continue
        items = [ordered[position][3] for position in positions]
        texts = [f"{item.title} {item.snippet}" for item in items]
        embed = local_embedding() if use_local_embedding else None
        scores = score_hybrid(query, texts, embed=embed) if embed else score_hybrid(query, texts)
        discriminates = len({score.rrf_score for score in scores}) > 1
        for position, score in zip(positions, scores, strict=True):
            preference = slots[position]
            # Strong relevance may break a close rule decision. Unresolved scope gets
            # a smaller boost, and the fusion never supplies an identity or reference.
            cap = (
                0.75
                if preference.scope in {"named_target", "execution_unit", "author_and_unit"}
                else 0.25
            )
            boost = round(cap * score.rrf_score, 2) if discriminates else 0.0
            slots[position] = replace(preference, hybrid=score, hybrid_boost=boost)

    ranked = list(slots)
    if any(pref.adjustment or pref.hybrid_boost for pref in slots.values()):
        ranked.sort(
            key=lambda position: (
                round(
                    ordered[position][0]
                    + slots[position].adjustment
                    - slots[position].hybrid_boost,
                    2,
                ),
                ordered[position][1],
                ordered[position][0],
            ),
        )
    if reranker_enabled():
        _rerank_shortlist(ordered, ranked, slots, questions, opportunity)
    for position, preference in slots.items():
        _, _, index, item, _ = ordered[position]
        preferences[index, item.source_id, item.url] = preference
    result = ordered.copy()
    for target, position in zip(slots, ranked, strict=True):
        result[target] = ordered[position]
    return result, preferences

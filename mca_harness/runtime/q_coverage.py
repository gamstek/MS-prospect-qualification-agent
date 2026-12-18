"""Order, prerequisites and ledger outcomes for a track's Q cards."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
import re
from typing import Literal, TypedDict

from ..config import Card, Config
from ..domain import (
    Claim, ClaimStatus, Entity, ObsStatus, Opportunity, QueryTask, RC, REASON_LABELS,
    Support, TaskStatus, ToolObservation, Track, WindowStatus,
)


CoverageStatus = Literal["verified", "no_support", "unavailable", "pending", "not_applicable"]
FirstProbeStatus = Literal[
    "sent", "fixture", "pending", "prerequisite", "no_source", "not_applicable",
]


class CardCoverage(TypedDict):
    card_id: str
    task: str
    status: CoverageStatus
    reason: str
    supporting_claims: int
    support_dimensions: list[str]
    observations: int
    requests: int
    fixture_requests: int
    first_probe_status: FirstProbeStatus
    first_probe_reason: str


class CoverageReceipt(TypedDict):
    cards: list[CardCoverage]
    total: int
    attempted: int
    fixture_attempted: int


_READ_PARENT_FIELDS = (
    "search_task_id", "evidence_followup_search_task_id", "article_search_task_id",
    "institution_procurement_search_task_id", "lot_search_task_id", "project_search_task_id",
    "regional_search_task_id",
)
_ACQUISITION_KEYS = frozenset({"AUT-IN-USE", "WIL-PROC-ACCEPTED", "WIL-PROC-OPERATIONAL"})
_CROSS_BORDER_SOURCES = frozenset({"S20", "S21", "S22", "S24"})
_EXACT_TEXT_CONNECTORS = frozenset({"bocha", "web_discovery"})
_UNAVAILABLE_REASONS = frozenset({
    RC.P_POLICY_DENIED, RC.P_TOOL_NOT_ALLOWED, RC.P_BUDGET_EXHAUSTED,
    RC.S_ACCESS_BLOCKED, RC.S_TOOL_FAILED, "MANUAL_ONLY", "SOURCE_CIRCUIT_OPEN",
})
_SUBDOMAIN_CARDS: dict[str, re.Pattern[str]] = {
    "Q17": re.compile(
        r"电池|正极|负极|电解质|固态电池|锂电|钠电|battery|electrolyte|cathode|anode", re.I
    ),
    "Q18": re.compile(
        r"催化|多孔|分子筛|吸附|mof|cof|zeolite|catalyst|catalys|porous|adsorption", re.I
    ),
    "Q19": re.compile(
        r"高分子|聚合物|涂层|薄膜|树脂|塑料|胶黏剂|polymer|coating|thin\s*film|resin|elastomer", re.I
    ),
    "Q20": re.compile(
        r"半导体|光刻胶|电子化学品|晶圆|光刻|semiconductor|photoresist|wafer|lithography", re.I
    ),
    "Q21": re.compile(
        r"纳米分散|浆料|乳液|胶体|粒径|slurry|dispersion|colloid|nanoparticle", re.I
    ),
    "Q22": re.compile(
        r"合金|金属|热处理|高温合金|钢|钛|镁|铝|alloy|metallurg|steel|titanium|heat\s*treatment", re.I
    ),
    "Q23": re.compile(
        r"陶瓷|粉体|烧结|耐火|氧化铝|氮化硅|碳化硅|ceramic|sinter|powder", re.I
    ),
}


def coverage_revisit_sources(config: Config, card: Card) -> tuple[str, ...]:
    """Offer routes that can send a literal query with no specialized filters."""
    if card.card_id == "Q15":  # Procurement lifecycle uses its scoped identifier route.
        return ()
    return tuple(source_id for source_id in card.source_ids
                 if (source := config.sources.get(source_id)) and source.enabled_by_default
                 and source.connector in _EXACT_TEXT_CONNECTORS)


def coverage_cards(config: Config, track: Track) -> tuple[Card, ...]:
    """Keep the playbook's explicit order and insert stage-only cards where listed."""
    playbook = config.playbooks.get(track.value)
    if playbook is None:
        return ()
    order = list(dict.fromkeys((*playbook.first_round, *playbook.targeted_rounds)))
    stage_order = dict.fromkeys(
        card_id for stage in playbook.stages
        if stage.stage_id in {"planning", "executing", "verifying", "gap_check"}
        for card_id in stage.allowed_cards
    )
    before = []
    for card_id in stage_order:
        if card_id in order:
            index = order.index(card_id)
            order[index:index] = before
            before = []
        else:
            before.append(card_id)
    order.extend(before)
    cards = (config.cards[card_id] for card_id in order if card_id in config.cards)
    return tuple(card for card in cards if card.track in {track.value, "both"})


def _scoped_accepted(claim: Claim, opportunity: Opportunity) -> bool:
    scope = (opportunity.run_id, opportunity.opportunity_id, opportunity.entity_id)
    return (claim.run_id, claim.opportunity_id, claim.entity_id) == scope and (
        claim.status is ClaimStatus.ACCEPTED
    )


def coverage_blocker(
    card: Card, entity: Entity, opportunity: Opportunity, config: Config, *,
    claims: Sequence[Claim] = (),
) -> tuple[CoverageStatus, str] | None:
    """Give an unmet first-attempt prerequisite that can be rechecked in later rounds.

    Broad discovery cards can still search a named subject with no material, instrument
    or project keyword. Cards checking an existing obligation retain its scope gate.
    """
    if card.track not in {opportunity.track.value, "both"}:
        return "not_applicable", "此卡属于另一评估轨迹。"
    if not entity.canonical_name.strip():
        return "pending", "缺少可用于公开核验的主体名称。"
    if entity.identity_status == "ambiguous" and card.card_id != "Q01":
        return "pending", "主体仍有歧义，先核验身份归属。"
    if not any(source in config.sources for source in card.source_ids):
        return "unavailable", "本次配置没有登记此卡的来源入口。"
    if card.card_id == "Q15" and not (opportunity.buyer and opportunity.project_ref):
        return "pending", "需先取得同一采购的采购人和项目或标包编号。"
    if card.card_id == "Q16" and not (
        opportunity.opportunity_type == "followup_task"
        or opportunity.window_status in {WindowStatus.ACCEPTED, WindowStatus.OPERATIONAL}
        or any(_scoped_accepted(claim, opportunity) and claim.support is Support.SUPPORT
               and claim.judgment_key in _ACQUISITION_KEYS for claim in claims)
    ):
        return "pending", "需先核到已购验收、实际在用或独立改造任务的原件。"
    if card.card_id == "Q25" and not (
        opportunity.project_ref or _cross_border_clue(entity)
        or any(_scoped_accepted(claim, opportunity) and claim.support is Support.SUPPORT
               and claim.source_id in _CROSS_BORDER_SOURCES for claim in claims)
    ):
        return "pending", "需先定位项目编号或可核对的境外主体、合作或披露线索。"
    if card.card_id in _SUBDOMAIN_CARDS:
        direction_parts: list[str] = [str(entity.material_direction or "")]
        attrs = entity.attrs or {}
        for key in ("main_direction", "research_field", "material_scope", "sub_direction"):
            if val := attrs.get(key):
                direction_parts.append(str(val))
        for claim in claims:
            if _scoped_accepted(claim, opportunity) and claim.dimension.value == "direction":
                direction_parts.append(str(claim.fact or ""))
                direction_parts.append(str(claim.quote or ""))
        direction_text = " ".join(part.strip() for part in direction_parts if part and part.strip())
        if not direction_text:
            return "pending", "需先核实研究方向后再匹配对应材料子类卡。"
        if not _SUBDOMAIN_CARDS[card.card_id].search(direction_text):
            return "not_applicable", "当前研究方向未涉及该细分材料子类，暂不展开此卡。"
    return None


def _cross_border_clue(entity: Entity) -> bool:
    attrs = entity.attrs or {}
    keys = ("foreign_legal_name", "international_project", "foreign_project_ref")
    if any(attrs.get(key) for key in keys):
        return True
    country = str(attrs.get("country_code") or attrs.get("country") or "").strip().casefold()
    return bool(country and country not in {"cn", "chn", "china", "pr china", "中国", "未知", "待核"})


def task_question_card(task: QueryTask) -> str:
    """Find the card set directly on a task or on its host-owned read route."""
    if task.card_id.startswith("Q"):
        return task.card_id
    if task.tool == "read_document":
        for field in ("evidence_followup", "retrieval_depth"):
            route = task.params.get(field)
            card = route.get("card_id") if isinstance(route, dict) else None
            if isinstance(card, str) and card.startswith("Q") and card[1:].isdigit():
                return card
    return ""


def card_lineage(tasks: Sequence[QueryTask]) -> dict[str, str]:
    """Map an observation task to its explicit search/card, including linked original reads."""
    by_task = {task.task_id: task for task in tasks}
    lineage: dict[str, str] = {}
    for task in tasks:
        current = task
        visited = set()
        while current is not None and current.task_id not in visited:
            if card := task_question_card(current):
                lineage[task.task_id] = card
                break
            visited.add(current.task_id)
            parent = next((current.params.get(key) for key in _READ_PARENT_FIELDS
                           if isinstance(current.params.get(key), str)
                           and current.params[key] in by_task), None)
            current = by_task.get(parent) if parent else None
    return lineage


def _outcome(
    observations: Sequence[ToolObservation], tasks: Sequence[QueryTask], supporting: int,
    blocker: tuple[CoverageStatus, str] | None, stop_reason: str,
    request_counts: Mapping[str, int],
) -> tuple[CoverageStatus, str]:
    if supporting:
        return "verified", "有与此卡判断对应的原件证据通过核验。"
    reached_original = any(obs.document_ids and obs.status.usable for obs in observations)
    clear_empty = any(obs.status is ObsStatus.EMPTY and request_counts.get(obs.task_id, 0) > 0
                      for obs in observations)
    if reached_original or clear_empty:
        return "no_support", "已检索或回读，当前未取得支持此卡的可入账证据。"
    if observations and all(_budget_preflight(obs) for obs in observations):
        return "pending", "任务已登记，剩余请求预算不足，尚未调用来源。"
    if observations and all(obs.stop_reason == RC.P_DUPLICATE_TASK
                            and not request_counts.get(obs.task_id, 0)
                            for obs in observations):
        return "pending", "只保存了去重记录，无法确认来源请求或结果。"
    unreachable = next((obs for obs in reversed(observations)
                        if obs.status in {ObsStatus.BLOCKED, ObsStatus.DEGRADED,
                                          ObsStatus.UNKNOWN_EMPTY}
                        or obs.stop_reason in _UNAVAILABLE_REASONS), None)
    if unreachable is not None:
        label = REASON_LABELS.get(unreachable.stop_reason or "", unreachable.status.value_cn)
        sent = any(request_counts.get(task.task_id, 0) > 0 for task in tasks)
        action = "已执行来源请求" if sent else "尚未发出请求"
        return "unavailable", f"{action}，{label}。"
    if any(task.status in {TaskStatus.BLOCKED, TaskStatus.FAILED}
           or task.stop_reason in _UNAVAILABLE_REASONS for task in tasks):
        return "unavailable", "任务受限或执行失败，仍需其他入口或人工复核。"
    if any(obs.status.usable for obs in observations):
        return "no_support", "已完成候选检索，尚无支持此卡且可入账的原件。"
    if blocker is not None:
        return blocker
    if stop_reason in REASON_LABELS:
        return "pending", f"尚无完成的观察记录。本次停止原因：{REASON_LABELS[stop_reason]}。"
    if tasks:
        return "pending", "任务已登记，尚无可判定的检索或回读观察。"
    return "pending", "尚未执行。"


def _budget_preflight(observation: ToolObservation) -> bool:
    return observation.stop_reason == RC.P_BUDGET_EXHAUSTED and not observation.request_count


def coverage_receipt(
    config: Config, opportunity: Opportunity, entity: Entity, *, tasks: Sequence[QueryTask],
    observations: Sequence[ToolObservation], claims: Sequence[Claim], stop_reason: str = "",
    unavailable_first_sources: Mapping[str, str] | None = None,
    sent_by_task: Mapping[str, int] | None = None,
    fixture_by_task: Mapping[str, int] | None = None,
) -> CoverageReceipt:
    """Summarize card execution independently of seven-dimension scoring.

    Evidence must come from this opportunity's original documents or from a focused
    local review of those same documents. Local reviews leave search coverage unchanged.
    Executed requests come from the transport audit. Fixture executions stay separate.
    """
    sent_by_task = sent_by_task or {}
    fixture_by_task = fixture_by_task or {}
    request_counts = {**fixture_by_task, **sent_by_task}
    scoped_tasks = [task for task in tasks if (task.run_id, task.opportunity_id)
                    == (opportunity.run_id, opportunity.opportunity_id)]
    lineage = card_lineage(scoped_tasks)
    task_by_card: dict[str, list[QueryTask]] = defaultdict(list)
    observations_by_card: dict[str, list[ToolObservation]] = defaultdict(list)
    retained_documents = set()
    for task in scoped_tasks:
        if card_id := lineage.get(task.task_id):
            task_by_card[card_id].append(task)
    for obs in observations:
        if (obs.run_id, obs.opportunity_id) == (opportunity.run_id, opportunity.opportunity_id):
            if obs.status.usable:
                retained_documents.update(obs.document_ids)
            if card_id := lineage.get(obs.task_id):
                observations_by_card[card_id].append(obs)
    accepted_by_doc: dict[str, list[Claim]] = defaultdict(list)
    accepted_from_review: dict[str, list[Claim]] = defaultdict(list)
    for claim in claims:
        if _scoped_accepted(claim, opportunity) and claim.support is not Support.BACKGROUND:
            accepted_by_doc[claim.document_id].append(claim)
            if (claim.review_card_id and claim.support is Support.SUPPORT
                    and (claim.validated_anchor or 0) > 0 and claim.document_id in retained_documents):
                accepted_from_review[claim.review_card_id].append(claim)

    cards: list[CardCoverage] = []
    attempted = 0
    fixture_attempted = 0
    for card in coverage_cards(config, opportunity.track):
        card_tasks = task_by_card[card.card_id]
        card_observations = observations_by_card[card.card_id]
        documents = {doc_id for obs in card_observations for doc_id in obs.document_ids}
        matched = {
            claim.claim_id: claim
            for doc_id in documents
            for claim in accepted_by_doc[doc_id]
            if claim.judgment_key in card.judgment_keys
        }
        locally_verified = {
            claim.claim_id: claim for claim in accepted_from_review[card.card_id]
            if claim.judgment_key in card.judgment_keys
        }
        only_local = not matched and bool(locally_verified)
        matched.update(locally_verified)
        requests = sum(sent_by_task.get(task.task_id, 0) for task in card_tasks)
        fixture_requests = sum(fixture_by_task.get(task.task_id, 0) for task in card_tasks)
        blocker = coverage_blocker(card, entity, opportunity, config, claims=claims)
        status, reason = _outcome(
            card_observations, card_tasks, len(matched), blocker, stop_reason, request_counts,
        )
        if only_local:
            reason = "本卡通过复核本机会的已读原件取得支持证据。"
        first_probe_status, first_probe_reason = first_probe_outcome(
            requests, blocker, (unavailable_first_sources or {}).get(card.card_id, ""),
            stop_reason, had_task=bool(card_tasks), fixture_requests=fixture_requests,
        )
        if first_probe_status == "pending" and any(
            _budget_preflight(obs) for obs in card_observations
        ):
            first_probe_reason = "尚未发出请求，本卡本次未获得首查额度。"
        attempted += first_probe_status == "sent"
        fixture_attempted += first_probe_status == "fixture"
        cards.append({
            "card_id": card.card_id, "task": card.task, "status": status, "reason": reason,
            "supporting_claims": len(matched), "observations": len(card_observations),
            "requests": requests, "first_probe_status": first_probe_status,
            "fixture_requests": fixture_requests,
            "first_probe_reason": first_probe_reason,
            "support_dimensions": sorted({
                claim.dimension.value for claim in matched.values()
                if claim.support is Support.SUPPORT
            }),
        })
    return {"cards": cards, "total": len(cards), "attempted": attempted,
            "fixture_attempted": fixture_attempted}


def first_probe_outcome(
    requests: int, blocker: tuple[CoverageStatus, str] | None, unavailable: str,
    stop_reason: str, *, had_task: bool, fixture_requests: int = 0,
) -> tuple[FirstProbeStatus, str]:
    """Describe the first external request independently of any retained local evidence."""
    if requests:
        return "sent", ""
    if fixture_requests:
        return "fixture", "已按冻结夹具模拟检索。"
    if blocker is not None:
        status, reason = blocker
        if status == "not_applicable":
            return "not_applicable", reason
        return ("no_source" if status == "unavailable" else "prerequisite"), reason
    if unavailable:
        return "no_source", unavailable
    if stop_reason == RC.S_BUDGET:
        return "pending", "尚未发出请求，运行已到预算上限。"
    if had_task:
        return "pending", "任务已登记，实际请求为零，仍待首查。"
    return "pending", "尚未发出首查请求。"

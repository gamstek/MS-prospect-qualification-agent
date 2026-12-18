"""Search objectives and original-document scope for opportunity-local gaps."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .. import util
from ..domain import (
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    DocumentVersion,
    Opportunity,
    Support,
)
from ..evidence.gap import G_MISSING_DIMENSION
from ..evidence.verifier import original_date_note, window_months_for
from ..tools.connectors.procurement import labelled_lot_refs

if TYPE_CHECKING:
    from ..config import Config
    from .context import PlanningContext


@dataclass(frozen=True)
class SearchObjective:
    goal: str
    cards: tuple[str, ...]
    sources: tuple[str, ...]
    terms: tuple[str, str]


_ACADEMIC = (
    SearchObjective("方法或补充材料中的本人分工、试样和实际表征",
                    ("Q02", "Q03"), ("S03", "S04", "S08", "S29"),
                    ("试样制备与表征", "specimen preparation and characterization")),
    SearchObjective("同一课题组送样、排期或复测记录中的工作量和等待时间",
                    ("Q04", "Q28"), ("S29", "S33", "S40"),
                    ("送样等待时长", "sample queue duration")),
    SearchObjective("同项目立项或经费表中的负责人、归口、金额和设备用途",
                    ("Q05", "Q30"), ("S05", "S29", "S33", "S38", "S43"),
                    ("项目设备费明细", "project equipment budget breakdown")),
    SearchObjective("同组实验记录中的在用系统、操作、批次或日志",
                    ("Q06", "Q29"), ("S25", "S29"),
                    ("实验控制运行日志", "laboratory control run log")),
    SearchObjective("实施方原件中的建设任务、排期、正式状态或后续更正",
                    ("Q14", "Q27"), ("S10", "S29"),
                    ("课题组改造实施计划", "laboratory upgrade implementation plan")),
    SearchObjective("课题组在用仪器、样品交接及客户侧导出接口",
                    ("Q24", "Q29"), ("S10", "S29", "S40"),
                    ("仪器结果导出权限", "instrument result export permissions")),
    SearchObjective("执行方安全评审中的数据权限、驻留和审计责任",
                    ("Q24", "Q29", "Q30"), ("S10", "S29", "S40"),
                    ("课题组数据权限审查", "laboratory data access review")),
)
_INDUSTRY = (
    SearchObjective("基地原件中的材料、实际工序和试样性能验证",
                    ("Q08", "Q10"), ("S11", "S14", "S15", "S19", "S29", "S36"),
                    ("中试试样工艺验证", "pilot specimen process validation")),
    SearchObjective("本基地运行台账中的批次周转、复检或积压",
                    ("Q13", "Q28"), ("S11", "S29"),
                    ("批次检验周转时间", "batch inspection turnaround")),
    SearchObjective("发行人原表或项目公告中的预算、金额、用途和归口",
                    ("Q09", "Q14", "Q30"), ("S10", "S11", "S24", "S29", "S37"),
                    ("专项检测设备预算", "dedicated testing equipment budget")),
    SearchObjective("实际运行记录中的在用系统、样品流转和批号关联",
                    ("Q13", "Q29"), ("S11", "S29"),
                    ("在用质检系统流转日志", "quality system sample tracking log")),
    SearchObjective("本基地实施计划、采购原件中的改造任务和时点",
                    ("Q12", "Q14", "Q27"), ("S10", "S11", "S19", "S29", "S37"),
                    ("中试实验室改造里程碑", "pilot laboratory upgrade milestones")),
    SearchObjective("客户端在用设备、接口状态、联锁和实际部署条件",
                    ("Q24", "Q29"), ("S10", "S29", "S40"),
                    ("在用设备接口验收", "installed equipment interface acceptance")),
    SearchObjective("基地操作规程、验收或评审对权限、联锁和数据留存的约束",
                    ("Q13", "Q24", "Q29", "Q30"), ("S10", "S11", "S29"),
                    ("质检数据留存审计", "quality data retention audit")),
)

_OBJECTIVES = {"academic": tuple(zip(Dimension, _ACADEMIC, strict=True)),
               "industry": tuple(zip(Dimension, _INDUSTRY, strict=True))}


@dataclass(frozen=True)
class GapSearch:
    dimension: Dimension
    goal: str
    terms: tuple[str, ...]
    routes: tuple[tuple[str, tuple[str, ...]], ...]
    basis: tuple[str, str] | None = None


def scoped_originals(
    claims: Iterable[Claim], documents: Mapping[str, DocumentVersion], opportunity: Opportunity,
    cutoff: str, *, config: Config | None = None,
) -> tuple[tuple[Claim, DocumentVersion], ...]:
    """Use accepted original citations bound to this opportunity, project and lot."""
    limit = util.parse_date(cutoff)
    if limit is None:
        return ()
    identity = (opportunity.run_id, opportunity.opportunity_id, opportunity.entity_id)
    local = [claim for claim in claims
             if (claim.run_id, claim.opportunity_id, claim.entity_id) == identity]
    conflicts = {claim.judgment_key for claim in local if claim.status is ClaimStatus.CONFLICT}
    superseded = {claim.supersedes for claim in local if claim.status is ClaimStatus.ACCEPTED}
    units = {util.norm_for_match(unit).casefold() for unit in
             (opportunity.execution_unit, opportunity.buyer, *opportunity.unit_aliases) if unit}
    project = util.nfkc(opportunity.project_ref or "").strip().casefold()
    lot = util.nfkc(opportunity.lot_ref or "").strip().casefold()
    eligible = []
    for claim in local:
        doc = documents.get(claim.document_id)
        if (
            doc is None or doc.run_id != opportunity.run_id
            or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or (doc.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"
            or claim.status is not ClaimStatus.ACCEPTED
            or claim.support not in {Support.SUPPORT, Support.REBUTTAL}
            or claim.claim_id in superseded or claim.judgment_key in conflicts
            or claim.claim_scope not in {"unit", "institution"}
            or util.norm_for_match(claim.applicable_unit).casefold() not in units
            or not claim.quote or not claim.locator
        ):
            continue
        published = util.parse_date(doc.publish_date or original_date_note(claim))
        event = util.parse_date(doc.event_date)
        if (published is None or published > limit
                or (doc.event_date and (event is None or event > limit))):
            continue
        if config is not None:
            months = window_months_for(claim.fact_class, config, support=claim.support)
            if (not util.in_window(published, limit, months)
                    or not config.policy.domain_allowed(doc.url)):
                continue
        quotes = tuple(citation.quote for citation in claim.citations if citation.locator)
        refs = {value.casefold() for quote in quotes
                for value in util.procurement_project_refs(quote)}
        lots = {value for quote in quotes for value in labelled_lot_refs(quote)}
        if project and (not util.citations_match_project_ref(quotes, project) or refs - {project}):
            continue
        if (lot and lots != {lot}) or (not lot and lots):
            continue
        eligible.append((claim, doc))
    return tuple(eligible)


def build_gap_search(ctx: PlanningContext, config: Config) -> tuple[GapSearch, ...]:
    """Project reachable missing-dimension targets without adding cards or changing routing."""
    opp = ctx.opportunity
    if (not config.policy.permitted("public_search")
            or ctx.entity.identity_status == "ambiguous" or ctx.entity.entity_id != opp.entity_id
            or ctx.entity.track != opp.track or ctx.entity.run_id != opp.run_id
            or ctx.run.run_id != opp.run_id):
        return ()
    # Lot/lifecycle and protected author searches retain their specialized host queries.
    if opp.lot_ref:
        return ()
    missing = {}
    for gap in ctx.gaps:
        if (gap.run_id == ctx.run.run_id and gap.opportunity_id == opp.opportunity_id
                and gap.status == "open" and gap.reason_code == G_MISSING_DIMENSION
                and gap.dimension is not None
                and ctx.current_dimension_anchors.get(gap.dimension.value) is None):
            missing[gap.dimension] = gap.priority
    cards = {card.card_id: card for card in ctx.available_cards}
    targets = []
    language = str((ctx.entity.attrs or {}).get("language") or "")
    chinese = language.startswith("zh") if language else util.has_cjk(
        f"{ctx.entity.canonical_name} {opp.execution_unit}"
    )
    for dimension, objective in _OBJECTIVES[opp.track.value]:
        if dimension not in missing:
            continue
        routes = []
        for card_id in objective.cards:
            card = cards.get(card_id)
            if (card is None or card_id in ctx.tried_cards or card_id in ctx.coverage_revisit_cards
                    or (card_id == "Q02" and ctx.round_index == 0)
                    or (card_id == "Q14" and opp.project_ref)):
                continue
            if not any(config.rubric.judgment_keys[key].dimension == dimension.value
                       for key in card.judgment_keys if key in config.rubric.judgment_keys):
                continue
            declared = card.source_ids
            if (card_id == "Q14" and opp.track.value == "academic"
                    and card_id in ctx.coverage_due_cards and "S29" in declared):
                declared = ("S29",)
            sources = tuple(
                sid for sid in declared if sid in objective.sources
                and (source := config.sources.get(sid)) and source.enabled_by_default
                and config.policy.domain_allowed(source.url)
                # The registry uses an explicit query for Q30; other templates replace it.
                and (sid not in card.source_queries or card_id == "Q30")
            )
            if sources:
                routes.append((card_id, sources))
        if routes:
            term = objective.terms[0 if chinese else 1]
            targets.append(GapSearch(dimension, objective.goal, (term,), tuple(routes)))
    return tuple(sorted(targets, key=lambda row: -missing[row.dimension]))

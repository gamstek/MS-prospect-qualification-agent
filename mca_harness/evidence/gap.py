"""Evidence gap queue ("补证队列") for one opportunity.

Gap sources (CONTRACTS §5.5 / V2 §5): missing dimensions in weight order, low
dimension confidence, pending qualification or unknown purchase window,
unresolved conflicts, missing company device table when integration claims aim
at level 4/5, and claims parked for human review.

``priority`` is deterministic: ``weight * 10 + fixed dimension-order bonus``,
with hard blockers (conflict / qualification / window / device table / review)
ranked ahead of ordinary missing dimensions, mirroring "先解决主体/基地、窗口
与安全禁项，再处理关键缺维" (V2 §5).  ``suggested_cards`` only uses cards that
the track playbook actually allows and whose ``judgment_keys`` overlap the gap,
at most two.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..config import Config
from ..domain import (
    DIMENSION_ORDER,
    DIMENSIONS,
    ClaimStatus,
    Dimension,
    DimensionScore,
    Gap,
    Opportunity,
    OpportunityScore,
    RC,
    Track,
)

G_MISSING_DIMENSION = "G_MISSING_DIMENSION"
G_LOW_CONFIDENCE = "G_LOW_CONFIDENCE"
G_QUALIFICATION_PENDING = "G_QUALIFICATION_PENDING"
G_WINDOW_UNKNOWN = "G_WINDOW_UNKNOWN"
G_PROJECT_FUNDING_UNCONFIRMED = "G_PROJECT_FUNDING_UNCONFIRMED"
G_ACADEMIC_ASSOCIATION = "G_ACADEMIC_ASSOCIATION"
G_ACADEMIC_INTENT = "G_ACADEMIC_INTENT"
G_ACADEMIC_NEED = "G_ACADEMIC_NEED"
G_ACADEMIC_NEED_PREVIEW = "G_ACADEMIC_NEED_PREVIEW"
G_INDUSTRY_ASSOCIATION = "G_INDUSTRY_ASSOCIATION"
G_INDUSTRY_INTENT = "G_INDUSTRY_INTENT"
G_INDUSTRY_NEED = "G_INDUSTRY_NEED"
G_INDUSTRY_NEED_PREVIEW = "G_INDUSTRY_NEED_PREVIEW"

BUSINESS_GAP_CODES = frozenset({G_ACADEMIC_ASSOCIATION, G_ACADEMIC_INTENT, G_ACADEMIC_NEED,
    G_ACADEMIC_NEED_PREVIEW, G_INDUSTRY_ASSOCIATION, G_INDUSTRY_INTENT, G_INDUSTRY_NEED, G_INDUSTRY_NEED_PREVIEW})

_BASE_PRIORITY = {
    G_ACADEMIC_ASSOCIATION: 450.0,
    G_ACADEMIC_INTENT: 440.0,
    G_ACADEMIC_NEED: 430.0,
    G_ACADEMIC_NEED_PREVIEW: 280.0,
    G_INDUSTRY_ASSOCIATION: 450.0,
    G_INDUSTRY_INTENT: 440.0,
    G_INDUSTRY_NEED: 430.0,
    G_INDUSTRY_NEED_PREVIEW: 280.0,
    G_QUALIFICATION_PENDING: 420.0,
    G_WINDOW_UNKNOWN: 410.0,
    RC.R_CONFLICT: 400.0,
    RC.R_DEVICE_TABLE_REQUIRED: 350.0,
    RC.R_REVIEW_REQUIRED: 340.0,
}
_MAX_CARDS = 2


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _dim(value: Any) -> Dimension | None:
    if value is None:
        return None
    if isinstance(value, Dimension):
        return value
    try:
        return Dimension(str(value))
    except ValueError:
        return None


def _status(claim: Any) -> str:
    return str(_value(_attr(claim, "status", "")) or "")


def _claim_id(claim: Any) -> str:
    return str(_attr(claim, "claim_id", "") or "")


def _track(opportunity: Opportunity) -> str:
    return str(_value(_attr(opportunity, "track", "") or ""))
def _max_weight(config: Config, dimension: Dimension | None) -> int:
    if dimension is None:
        return 0
    weights = getattr(config.rubric, "weights", {}) or {}
    return max(
        (int((table or {}).get(dimension.value, 0) or 0) for table in weights.values()),
        default=0,
    )


def _weight_for_track(config: Config, dimension: Dimension | None, track: str) -> int:
    """Use this track's weight for descriptions/priority; fall back to the max."""
    if dimension is None:
        return 0
    weights = getattr(config.rubric, "weights", {}) or {}
    table = weights.get(track) or {}
    value = int((table or {}).get(dimension.value, 0) or 0)
    return value if value else _max_weight(config, dimension)


def _priority_for_track(gap: Gap, config: Config, track: str) -> float:
    dimension = _dim(_attr(gap, "dimension", None))
    code = str(_attr(gap, "reason_code", "") or "")
    if code in _BASE_PRIORITY:
        return float(_BASE_PRIORITY[code] + _order_bonus(dimension))
    return float(_weight_for_track(config, dimension, track) * 10.0 + _order_bonus(dimension))


def _order_bonus(dimension: Dimension | None) -> int:
    """Earlier dimensions win ties ("同权重按表列顺序")."""
    if dimension is None:
        return 0
    index = DIMENSION_ORDER.get(dimension.value, len(DIMENSIONS))
    return len(DIMENSIONS) - index


def priority_for(gap: Gap, config: Config) -> float:
    """Deterministic prioritisation of a gap (larger = handle sooner)."""
    dimension = _dim(_attr(gap, "dimension", None))
    base = _max_weight(config, dimension) * 10.0 + _order_bonus(dimension)
    code = str(_attr(gap, "reason_code", "") or "")
    if code in _BASE_PRIORITY:
        return float(_BASE_PRIORITY[code] + _order_bonus(dimension))
    return float(base)


def _rubric_keys(dimension: Dimension, config: Config) -> set[str]:
    keys = getattr(config.rubric, "judgment_keys", {}) or {}
    return {str(key) for key, info in keys.items() if str(_attr(info, "dimension", "")) == dimension.value}


def _gap_key_set(gap: Gap, config: Config) -> set[str]:
    judgment_key = str(_attr(gap, "judgment_key", "") or "")
    if judgment_key:
        return {judgment_key}
    reason_code = str(_attr(gap, "reason_code", "") or "")
    if reason_code == G_QUALIFICATION_PENDING:
        return {"DIR-IDENTITY", "PUR-GROUP-REVENUE"}
    if reason_code == G_WINDOW_UNKNOWN:
        keys = getattr(config.rubric, "judgment_keys", {}) or {}
        return {
            str(key)
            for key, info in keys.items()
            if str(_attr(info, "fact_class", "")) == "willingness.procurement_event"
        }
    dimension = _dim(_attr(gap, "dimension", None))
    return _rubric_keys(dimension, config) if dimension is not None else set()


def suggested_cards(gap: Gap, config: Config, track: str) -> list[str]:
    """Up to two allowed cards whose judgment keys cover the gap."""
    keys = _gap_key_set(gap, config)
    if not keys:
        return []
    playbook = (getattr(config, "playbooks", {}) or {}).get(str(track or ""))
    ordered: list[str] = []
    if playbook is not None:
        ordered.extend(str(c) for c in getattr(playbook, "targeted_rounds", ()) or ())
        ordered.extend(
            str(c)
            for c in getattr(playbook, "first_round", ()) or ()
            if str(c) not in ordered
        )
    cards = getattr(config, "cards", {}) or {}

    picked: list[str] = []
    for card_id in ordered:
        card = cards.get(card_id)
        if card is None:
            continue
        if keys & {str(k) for k in (getattr(card, "judgment_keys", ()) or ())}:
            picked.append(card_id)
        if len(picked) >= _MAX_CARDS:
            return picked
    if picked:
        return picked
    # Fallback: any card allowed for the track, still filtered by judgment keys.
    try:
        fallback = config.cards_for(track)
    except Exception:  # pragma: no cover - tolerant config
        fallback = []
    for card in fallback:
        card_id = str(getattr(card, "card_id", "") or "")
        if not card_id or card_id in picked:
            continue
        if keys & {str(k) for k in (getattr(card, "judgment_keys", ()) or ())}:
            picked.append(card_id)
        if len(picked) >= _MAX_CARDS:
            break
    return picked


# --------------------------------------------------------------------------- #
# gap building
# --------------------------------------------------------------------------- #
def _qualification_status(score: OpportunityScore | None) -> str:
    if score is None:
        return "pending"
    qualification = _attr(score, "qualification", {}) or {}
    if not isinstance(qualification, Mapping):
        return "pending"
    return str(qualification.get("status") or "pending")


def _resolve_dimension_scores(score: OpportunityScore | None) -> dict[str, DimensionScore]:
    dimensions = _attr(score, "dimensions", {}) or {}
    return dict(dimensions) if isinstance(dimensions, Mapping) else {}


def build_gaps(
    opportunity: Opportunity,
    score: OpportunityScore | None,
    claims: Sequence[Any],
    config: Config,
    *,
    run_id: str,
) -> list[Gap]:
    """Build the deterministic, de-duplicated gap queue for one opportunity."""
    opp_id = str(_attr(opportunity, "opportunity_id", "") or "")
    track = _track(opportunity)
    claims = list(claims or ())
    dimension_scores = _resolve_dimension_scores(score)
    accepted = [c for c in claims if _status(c) in ("", ClaimStatus.ACCEPTED.value)]

    gaps: list[Gap] = []
    seen: set[str] = set()

    def add(
        reason_code: str,
        description: str,
        *,
        dimension: Dimension | None = None,
        judgment_key: str | None = None,
        cards: tuple[str, ...] | None = None,
    ) -> None:
        dim_value = dimension.value if dimension is not None else ""
        gap_id = util.make_id("G", run_id, opp_id, reason_code, dim_value, judgment_key or "")
        if gap_id in seen:
            return
        seen.add(gap_id)
        gap = Gap(
            gap_id=gap_id,
            run_id=str(run_id),
            opportunity_id=opp_id,
            reason_code=reason_code,
            description=description,
            dimension=dimension,
            judgment_key=judgment_key,
            suggested_cards=(),
            priority=0.0,
            status="open",
            created_at="",
        )
        gap.suggested_cards = cards if cards is not None else tuple(suggested_cards(gap, config, track))
        gap.priority = _priority_for_track(gap, config, track)
        gaps.append(gap)

    workflow = getattr(score, "business_workflow", None)
    if workflow is not None:
        from ..decision.workflow import parallel_workflow_enabled

        parallel = parallel_workflow_enabled(config)
        if workflow.stopped:
            return []
        pain = dimension_scores.get(Dimension.PAIN.value)
        pain_known = (_attr(pain, "anchor", None) or 0) >= 3
        need_cards = ("Q29", "Q28") if pain_known else ("Q28", "Q29")
        bound_purchase = _attr(opportunity, "buyer") and _attr(opportunity, "project_ref")
        if track == Track.INDUSTRY.value:
            intent_cards = ("Q15", "Q27", "Q14") if bound_purchase else ("Q27", "Q14", "Q15")
            workflow_gaps = (
                (workflow.association, G_INDUSTRY_ASSOCIATION, Dimension.DIRECTION, ("Q08", "Q10")),
                (workflow.intent, G_INDUSTRY_INTENT, Dimension.WILLINGNESS, intent_cards),
                (workflow.need, G_INDUSTRY_NEED, Dimension.INTEGRATION, (*need_cards, "Q13", "Q24")),
            )
        else:
            association_cards = (("Q03", "Q26") if _qualification_status(score) == "pass"
                                 else ("Q03", "Q01", "Q02"))
            workflow_gaps = (
                (workflow.association, G_ACADEMIC_ASSOCIATION, Dimension.DIRECTION, association_cards),
                (workflow.intent, G_ACADEMIC_INTENT, Dimension.WILLINGNESS, ("Q14", "Q27", "Q15")),
                (workflow.need, G_ACADEMIC_NEED, Dimension.INTEGRATION, (*need_cards, "Q04", "Q24")),
            )
        for step, code, dimension, cards in workflow_gaps:
            configured_cards = tuple(card_id for card_id in cards if card_id in config.cards)[:_MAX_CARDS]
            if step.status == "pending":
                add(code, step.reason, dimension=dimension, cards=configured_cards)
                if not parallel:
                    break
            elif parallel and step.status == "waiting" and step is workflow.intent:
                add(code, "并行定位同主体、执行单元或项目的正式建设与采购原件，归属尚待核。",
                    dimension=dimension, cards=configured_cards)
            elif parallel and step.status == "waiting" and step is workflow.need:
                preview = G_INDUSTRY_NEED_PREVIEW if track == Track.INDUSTRY.value else G_ACADEMIC_NEED_PREVIEW
                add(preview, "需求预研：定向查实际工序、设备和测试记录，供核实建设意愿及范围后再判断一期需求。",
                    dimension=Dimension.INTEGRATION if pain_known else Dimension.PAIN, cards=configured_cards)

    # 1) unresolved conflicts --------------------------------------------- #
    conflict_groups: dict[tuple[str, str], list[str]] = {}
    for claim in claims:
        if _status(claim) != ClaimStatus.CONFLICT.value:
            continue
        dimension = _dim(_attr(claim, "dimension", None))
        key = (dimension.value if dimension is not None else "", str(_attr(claim, "judgment_key", "") or ""))
        conflict_groups.setdefault(key, []).append(_claim_id(claim))
    conflict_dims: set[str] = set()
    for (dim_value, judgment_key) in sorted(conflict_groups):
        dimension = _dim(dim_value) if dim_value else None
        if dimension is not None:
            conflict_dims.add(dimension.value)
        add(
            RC.R_CONFLICT,
            f"未解决冲突：{judgment_key or (dimension.value_cn if dimension else '')}"
            f" 存在正反证据，需按原件裁决（证据 {', '.join(c for c in conflict_groups[(dim_value, judgment_key)] if c)}）",
            dimension=dimension,
            judgment_key=judgment_key or None,
        )

    # 2) missing dimensions (weight order) --------------------------------- #
    for dimension in DIMENSIONS:
        if dimension.value in conflict_dims:
            continue
        dim_score = dimension_scores.get(dimension.value)
        anchor = _attr(dim_score, "anchor", None) if dim_score is not None else None
        if anchor is not None:
            continue
        weight = _weight_for_track(config, dimension, track)
        cards = None
        if (dimension == Dimension.PURCHASING_POWER and workflow is not None
                and workflow.intent.status == "passed" and "Q30" in config.cards):
            cards = ("Q30", "Q09" if track == Track.INDUSTRY.value else "Q05")
        add(
            G_MISSING_DIMENSION,
            f"缺维度：{dimension.value_cn} 无成立锚点（权重 {weight}），需补可定位同机会证据",
            dimension=dimension, cards=cards,
        )

    # 3) low dimension confidence ------------------------------------------ #
    for dimension in DIMENSIONS:
        if dimension.value in conflict_dims:
            continue
        dim_score = dimension_scores.get(dimension.value)
        anchor = _attr(dim_score, "anchor", None) if dim_score is not None else None
        if anchor is None:
            continue
        confidence = str(_value(_attr(dim_score, "confidence", "")) or "")
        if confidence == "low":
            add(
                G_LOW_CONFIDENCE,
                f"低置信：{dimension.value_cn} 仅有单一/弱来源，需交叉核验另一独立来源",
                dimension=dimension,
            )

    purchasing = dimension_scores.get(Dimension.PURCHASING_POWER.value)
    if track == Track.INDUSTRY.value and _attr(purchasing, "anchor", None) == 1:
        from .financial_tables import ISSUER_RD_EXPENSE_WEAK_REASON

        if any(ISSUER_RD_EXPENSE_WEAK_REASON in (_attr(claim, "reasons", ()) or ()) for claim in accepted):
            add(
                G_PROJECT_FUNDING_UNCONFIRMED,
                "已核发行主体研发费用，购买力为弱证据；仍需补本机会的专项经费、设备预算或预算归口",
                dimension=Dimension.PURCHASING_POWER, judgment_key="PUR-UNIT-FUND",
            )

    # 4) pending qualification --------------------------------------------- #
    qualification = _qualification_status(score)
    if qualification == "pending":
        reasons = []
        if score is not None:
            reasons = list(_attr(score, "qualification", {}).get("reasons", ()) or ())
        add(
            G_QUALIFICATION_PENDING,
            "资格未决：身份/营收门槛尚无足够证据"
            + (f"（{', '.join(str(r) for r in reasons)}）" if reasons else ""),
        )

    # 5) unverified purchase window ---------------------------------------- #
    window = "unknown"
    if score is not None:
        window = str(_attr(score, "window_status", "") or "unknown")
    if window == "unknown":
        discovery_cards = (tuple(card for card in (("Q15", "Q14") if _attr(opportunity, "project_ref")
                                                    else ("Q14", "Q27")) if card in config.cards)
                           if track == Track.ACADEMIC.value else None)
        add(G_WINDOW_UNKNOWN, "窗口未核：尚未确认本机会的采购/建设窗口状态与有效期限", cards=discovery_cards)

    # 6) missing device table when integration aims at 4/5 ----------------- #
    if getattr(config, "device_table", None) is None:
        needs_device = False
        for claim in claims:
            dimension = _dim(_attr(claim, "dimension", None))
            if dimension is not Dimension.INTEGRATION:
                continue
            proposed = _attr(claim, "proposed_anchor", None)
            validated = _attr(claim, "validated_anchor", None)
            try:
                if (proposed is not None and int(proposed) >= 4) or (
                    validated is not None and int(validated) >= 4
                ):
                    needs_device = True
                    break
            except (TypeError, ValueError):
                continue
        if needs_device:
            add(
                RC.R_DEVICE_TABLE_REQUIRED,
                "设备表缺失：集成项需要 4/5 分证据，但本批无公司设备表版本/行号/接口文档",
                dimension=Dimension.INTEGRATION,
            )

    # 7) claims parked for human review ------------------------------------ #
    review_groups: dict[tuple[str, str], list[str]] = {}
    for claim in claims:
        if _status(claim) != ClaimStatus.GAP.value:
            continue
        dimension = _dim(_attr(claim, "dimension", None))
        key = (dimension.value if dimension is not None else "", str(_attr(claim, "judgment_key", "") or ""))
        review_groups.setdefault(key, []).append(_claim_id(claim))
    for (dim_value, judgment_key) in sorted(review_groups):
        dimension = _dim(dim_value) if dim_value else None
        claim_ids = ", ".join(c for c in review_groups[(dim_value, judgment_key)] if c)
        add(
            RC.R_REVIEW_REQUIRED,
            f"人工复核：{judgment_key or (dimension.value_cn if dimension else '')}"
            f" 的归属/口径无法自动判定，需核验人裁决"
            + (f"（证据 {claim_ids}）" if claim_ids else ""),
            dimension=dimension,
            judgment_key=judgment_key or None,
        )

    gaps.sort(
        key=lambda gap: (
            -float(gap.priority or 0.0),
            DIMENSION_ORDER.get(gap.dimension.value, len(DIMENSIONS)) if gap.dimension else len(DIMENSIONS),
            str(gap.judgment_key or ""),
            gap.gap_id,
        )
    )
    return gaps


__all__ = [
    "BUSINESS_GAP_CODES",
    "G_LOW_CONFIDENCE",
    "G_MISSING_DIMENSION",
    "G_QUALIFICATION_PENDING",
    "G_WINDOW_UNKNOWN",
    "build_gaps",
    "priority_for",
    "suggested_cards",
]

"""Stage evidence scores and separate Q-card statistics from one frozen opportunity."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

from ..config import Config
from ..domain import (
    DIMENSIONS,
    RC,
    Claim,
    ClaimStatus,
    Dimension,
    DimensionScore,
    Opportunity,
    Run,
    Support,
)
from ..evidence.verifier import scoring_source_issue
from ..runtime.q_coverage import CoverageReceipt
from ..util import parse_date, sha256_text
from .information_types import InformationProfile
from .radar import RadarEvidence, write_q_card_radar
from .reader import _ReaderReport


def q_card_axis_counts(
    config: Config,
    receipt: CoverageReceipt,
) -> tuple[dict[Dimension, int], dict[Dimension, int]]:
    """Count unique supported cards and registered cards for each radar axis."""
    registered = {dimension: set() for dimension in DIMENSIONS}
    supported = {dimension: set() for dimension in DIMENSIONS}
    keys = config.rubric.judgment_keys
    for row in receipt["cards"]:
        card_id = row["card_id"]
        card = config.cards[card_id]
        declared = {keys[key].dimension for key in card.judgment_keys if key in keys}
        for dimension in DIMENSIONS:
            if dimension.value in declared:
                registered[dimension].add(card_id)
                if dimension.value in row["support_dimensions"]:
                    supported[dimension].add(card_id)
    return (
        {dimension: len(supported[dimension]) for dimension in DIMENSIONS},
        {dimension: len(registered[dimension]) for dimension in DIMENSIONS},
    )


def _verified_anchor(
    row: DimensionScore,
    claims: Mapping[str, Claim],
    reader: _ReaderReport,
) -> int | None:
    """Keep a frozen level only when every cited claim is eligible for this axis."""
    level = row.anchor
    if type(level) is not int or not 0 <= level <= 5 or not row.claim_ids:
        return None
    cutoff = parse_date(reader.run.cutoff_date)
    has_rebuttal = False
    cited_classes = set()
    for claim_id in row.claim_ids:
        claim = claims.get(claim_id)
        if (
            not claim_id
            or not claim
            or claim.dimension != row.dimension
            or claim.claim_scope in {"group", "unknown"}
            or type(claim.validated_anchor) is not int
        ):
            return None
        cited_classes.add(claim.fact_class)
        doc = reader.documents.get(claim.document_id)
        if not doc or doc.run_id != reader.run.run_id or doc.document_id != claim.document_id:
            return None
        published = parse_date(doc.publish_date)
        if (published and cutoff and published > cutoff) or scoring_source_issue(
            claim, doc, cutoff
        ):
            return None
        if claim.support is Support.REBUTTAL and claim.validated_anchor == 0:
            has_rebuttal = True
        elif claim.support is not Support.SUPPORT or claim.validated_anchor not in range(1, 6):
            return None
    # A required module at zero can coexist with positive evidence for other modules.
    if has_rebuttal != (level == 0) or not cited_classes.issuperset(row.fact_classes):
        return None
    return level


def _radar_evidence(
    reader: _ReaderReport,
    opportunity: Opportunity,
    claims: Sequence[Claim],
    conflicts: set[Dimension],
    receipt: CoverageReceipt,
) -> RadarEvidence:
    """Project frozen levels without borrowing claims or filling gaps from card counts."""
    key = opportunity.opportunity_id
    score = reader.scores.get(key)
    by_id = {claim.claim_id: claim for claim in claims}
    levels: dict[Dimension, int | None] = dict.fromkeys(DIMENSIONS)
    fact_counts: dict[Dimension, int] = {}
    if score and score.track == opportunity.track and score.run_id == reader.run.run_id:
        for dim in DIMENSIONS:
            row = score.dimensions.get(dim.value)
            if row is None or row.dimension != dim:
                continue
            if RC.R_CONFLICT in row.notes or f"{RC.R_CONFLICT}:{dim.value}" in score.risk:
                conflicts.add(dim)
            if dim not in conflicts:
                levels[dim] = _verified_anchor(row, by_id, reader)
                if levels[dim] is not None:
                    fact_counts[dim] = len(set(row.claim_ids))
    covered = sum(
        reader.config.rubric.weight(opportunity.track.value, dim.value)
        for dim, level in levels.items()
        if level is not None
    )
    return RadarEvidence(
        levels=levels,
        conflicts=frozenset(conflicts),
        coverage_percent=covered,
        attempted=receipt["attempted"],
        registered=receipt["total"],
        simulated=receipt["fixture_attempted"],
        fact_counts=fact_counts,
        probe_auditable=reader.card_activity[key].auditable,
    )


def stage_q_card_radars(
    staging: Path,
    run: Run,
    config: Config,
    views: Mapping[str, Any],
    *,
    snapshot_id: str,
    traceable: AbstractSet[str],
) -> tuple[list[str], dict[str, Path]]:
    """Render opportunity charts and return their shared Markdown and staged paths.

    Args:
        staging: Directory holding the Markdown files and their companion images.
        run: Batch supplying the scope and tracks for the report reader.
        config: Frozen rules supplying card membership and judgment dimensions.
        views: Frozen opportunities, findings, and their task and observation lineage.
        snapshot_id: Stable namespace for published image filenames.
        traceable: Claim IDs rechecked against the archived originals during publication.

    Returns:
        Markdown to place below the report title and a mapping of artifact names to paths.
    """
    # The reader sorts on score.opportunity_id. Drop miskeyed rows before ordering.
    scores = {key: score for key, score in views["scores"].items() if score.opportunity_id == key}
    reader = _ReaderReport(run, config, {**views, "scores": scores}, None, traceable, None)
    claims = defaultdict(list)
    conflicts = defaultdict(set)
    for claim in views["claims"]:
        key = claim.opportunity_id
        opp = reader.opportunities.get(key)
        if not opp or claim.run_id != run.run_id or claim.entity_id != opp.entity_id:
            continue
        if claim.status is ClaimStatus.CONFLICT:
            conflicts[key].add(claim.dimension)
        elif claim.status is ClaimStatus.ACCEPTED and claim.claim_id in traceable:
            claims[key].append(claim)
    for conflict in reader.conflicts:
        if conflict.run_id != run.run_id:
            continue
        key = conflict.opportunity_id
        rule = config.rubric.judgment_keys.get(conflict.judgment_key)
        if rule:
            conflicts[key].add(Dimension(rule.dimension))
        conflicts[key].update(
            claim.dimension for claim in claims[key] if claim.claim_id in conflict.claim_ids
        )

    profiles = views.get("information_profiles", {})
    blocks, paths = [], {}
    for opportunity_id in reader.order:
        opportunity = reader.opportunities[opportunity_id]
        activity = reader.card_activity.get(opportunity_id)
        if activity is None:
            continue
        receipt = activity.receipt
        counts, totals = q_card_axis_counts(config, receipt)
        evidence = _radar_evidence(
            reader,
            opportunity,
            claims[opportunity_id],
            conflicts[opportunity_id],
            receipt,
        )
        image_key = sha256_text(f"{snapshot_id}/{opportunity_id}")[:16]
        path = staging / f"q-radar-{image_key}.png"
        profile = profiles.get(opportunity_id) if isinstance(profiles, Mapping) else None
        if not isinstance(profile, InformationProfile) or profile.opportunity_id != opportunity_id:
            profile = None
        write_q_card_radar(path, counts, totals, evidence=evidence, profile=profile)
        paths[f"q_radar_{len(paths) + 1}"] = path
        # Chainlit history recognizes this exact alt text and filename pattern.
        image = f"![七维 Q 卡核验雷达图]({path.name})"
        if len(reader.order) > 1:
            image = f"**{reader.label(opportunity_id)}**\n\n{image}"
        blocks.append(image)
    return blocks, paths


def insert_report_intro(markdown: str, charts: Sequence[str]) -> str:
    """Insert the chart block just below the Markdown report title."""
    if not charts:
        return markdown
    title, _, content = markdown.partition("\n")
    caption = (
        "信息等级仅供人工复核，不计分。信息加权覆盖率为有资料（L1–L5）维度的权重之和。"
        "七维证据评分的绿色实线按同一机会的冻结档位绘制（0–5 档）。0 档须有已核反证。"
        "蓝色虚线按同一套 0–5 档业务条件预估，实心点沿用已核档位，空心点待人工复核。"
        "两条线共用平方根刻度，三圈由内向外为 1、3、5 档，具体数值见图右侧。"
        "若单条线索能补上空缺或支持更高档位，只在预估栏显示，已核反证固定为 0 档。"
        "无法估分时虚线向内折返，不画点，表中用横线表示。预估不影响正式评分或排序。"
        "冲突维度保留提示，不绘制已核档位。"
        "加权证据覆盖率为已核维度的权重之和。"
        "“依据 / 待查”列按维度统计已核档位引用的不同事实，缺档时列出待核内容。"
        "详报中的同卡支持须匹配该卡的核验问题，跨卡引用仍可作为评分依据。"
        "Q 卡实查按外部首查启动回执计数，模拟另列，缺少回执时标明。"
    )
    intro = "\n\n".join((*charts, caption))
    return f"{title}\n\n{intro}\n\n{content.lstrip()}"

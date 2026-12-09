"""Stage report images from the frozen Q-card evidence records."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence, Set
from pathlib import Path
from typing import Any

from ..config import Config
from ..domain import DIMENSIONS, Dimension, Run
from ..runtime.q_coverage import CoverageReceipt, coverage_receipt
from ..util import sha256_text
from .radar import write_q_card_radar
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


def stage_q_card_radars(
    staging: Path,
    run: Run,
    config: Config,
    views: Mapping[str, Any],
    *,
    snapshot_id: str,
    traceable: Set[str],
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
    reader = _ReaderReport(run, config, views, None, traceable, None)
    tasks, observations, claims = defaultdict(list), defaultdict(list), defaultdict(list)
    for task in views["tasks"]:
        tasks[task.opportunity_id].append(task)
    for observation in views["observations"]:
        observations[observation.opportunity_id].append(observation)
    for claim in views["claims"]:
        if claim.claim_id in traceable:
            claims[claim.opportunity_id].append(claim)

    blocks, paths = [], {}
    for opportunity_id in reader.order:
        opportunity = reader.opportunities[opportunity_id]
        entity = reader.entities.get(opportunity.entity_id)
        if entity is None:
            continue
        receipt = coverage_receipt(
            config,
            opportunity,
            entity,
            tasks=tasks[opportunity_id],
            observations=observations[opportunity_id],
            claims=claims[opportunity_id],
        )
        counts, totals = q_card_axis_counts(config, receipt)
        image_key = sha256_text(f"{snapshot_id}/{opportunity_id}")[:16]
        path = staging / f"q-radar-{image_key}.png"
        write_q_card_radar(path, counts, totals)
        paths[f"q_radar_{len(paths) + 1}"] = path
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
    caption = "轴长为该维度有已核支持证据的 Q 卡数，同卡在同一维度只计一次。"
    intro = "\n\n".join((*charts, caption))
    return f"{title}\n\n{intro}\n\n{content.lstrip()}"

"""Adapt locatable information signals to the stricter saved-original review."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from .. import util
from ..domain import (
    AccessLevel,
    ClaimProposal,
    Dimension,
    DocType,
    DocumentVersion,
    Entity,
    Opportunity,
    Track,
)
from ..tools.connectors.procurement import labelled_lot_refs

_CHARACTERS = re.compile(r"字符 (\d+)–(\d+)$")
_CLAUSE = re.compile(r"(?:[^，,\n]|(?<=\d),(?=\d))+")


@dataclass(frozen=True)
class SavedLead:
    """A contiguous excerpt and its candidate keys, pending model verification."""

    dimension: Dimension
    excerpt: str
    start: int
    end: int
    judgment_keys: tuple[str, ...]

    def contains_citations(self, proposal: ClaimProposal, original: str) -> bool:
        """Require every citation to locate uniquely within the selected source clause."""
        return all(
            util.find_quote(citation.quote, self.excerpt).found
            and util.count_occurrences(citation.quote, original) == 1
            for citation in proposal.citations
        )


def saved_leads(
    document: DocumentVersion,
    text: str,
    entity: Entity,
    opportunity: Opportunity,
    missing: set[str],
) -> Iterator[SavedLead]:
    """Yield local, attributable excerpts from this opportunity's retained original."""
    if (
        document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
        or document.doc_type in {DocType.PAPER, DocType.PRODUCT_MANUAL, DocType.STANDARD}
        or (document.identifiers or {}).get("candidate_scope") == "institution_lead"
    ):
        return
    # Load only the extraction helpers, after the runtime and reporting packages initialize.
    from ..reporting.information_signals import extract_signals, review_keys

    if opportunity.track is Track.ACADEMIC:
        names = (entity.canonical_name, *entity.aliases)
        unit = (
            opportunity.execution_unit if opportunity.execution_unit != entity.primary_unit else ""
        )
    else:
        unit = ""
        names = (opportunity.site,) if opportunity.site else (
            opportunity.execution_unit, *opportunity.unit_aliases
        )
    for signal in extract_signals(text, entity=entity, opportunity=opportunity, document=document):
        if (
            signal.separate
            or signal.dimension.value not in missing
            or (
                opportunity.project_ref
                and not util.citations_match_project_ref((signal.excerpt,), opportunity.project_ref)
            )
            or (
                opportunity.lot_ref
                and labelled_lot_refs(signal.excerpt) != {opportunity.lot_ref.casefold()}
            )
        ):
            continue
        location = _CHARACTERS.search(signal.locator)
        if location is None:
            continue
        start, end = int(location[1]) - 1, int(location[2])
        if start < 0 or text[start:end] != signal.excerpt:
            continue
        signal_keys = set(review_keys(signal.dimension, signal.excerpt))
        # The report may carry scope forward. Require the actor in the scoring excerpt.
        for clause in _CLAUSE.finditer(signal.excerpt):
            excerpt = clause[0].strip()
            if not util.contains_any(excerpt, names) or (
                unit and not util.contains_any(excerpt, (unit,))
            ):
                continue
            keys = tuple(
                key for key in review_keys(signal.dimension, excerpt) if key in signal_keys
            )
            if keys:
                begin = start + clause.start() + len(clause[0]) - len(clause[0].lstrip())
                yield SavedLead(signal.dimension, excerpt, begin, begin + len(excerpt), keys)

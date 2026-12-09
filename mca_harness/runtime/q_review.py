"""Select a Q card and existing originals for a focused evidence review."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .. import util
from ..academic_papers import paper_identity, topic_only_abstract
from ..config import Card, Config
from ..domain import (
    RC,
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    DocType,
    DocumentVersion,
    Entity,
    Opportunity,
    OpportunityScore,
    Support,
    ToolObservation,
    Track,
)
from ..errors import StoreError
from ..evidence.verifier import anchor_fact_classes
from .q_coverage import coverage_blocker, coverage_cards
from .reading_passages import document_passages

# These cues rank originals only. They do not establish a fact or a score.
_REVIEW_CUES = {
    Dimension.DIRECTION: re.compile(
        r"制样|制备|批次|实测|表征|高通量|(?:prepar|fabricat|characteri[sz]|measur)\w+|"
        r"batch(?:es)?|high[- ]throughput",
        re.IGNORECASE,
    ),
    Dimension.PAIN: re.compile(
        r"人工|手工|反复|排队|等待|积压|同批|复测|逐个|逐件|样品交接|高通量|"
        r"manual|by hand|labor[- ]intensive|repeated|turnaround|bottleneck|backlog",
        re.IGNORECASE,
    ),
    Dimension.AUTOMATION: re.compile(
        r"自动|上料|进样|扫码|控制|软件|数据分析|在线测试|程序升温|数字化|算法|信号重建|"
        r"automat\w+|programm?ed|autosampler|script|ELN|LIMS|barcode|algorithm|reconstruct\w*",
        re.IGNORECASE,
    ),
    Dimension.INTEGRATION: re.compile(
        r"样品编号|送样|结果回传|数据导出|载具|接口|联调|样品制备|"
        r"sample (?:holder|transfer|preparation|identifiers?)|data (?:export|acquisition)|"
        r"interface|specimen (?:holder|transfer)",
        re.IGNORECASE,
    ),
}
_REVIEW_ACCESS = {AccessLevel.ABSTRACT, AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}


@dataclass(frozen=True)
class RoleReviewBasis:
    """Two originals naming the same unit, with the actual responsibility still open."""

    unit: str
    action_id: str
    action_quote: str
    team_id: str
    team_quote: str


@dataclass(frozen=True)
class QReview:
    """One low-tier Q-card question with its locally available evidence."""

    card: Card
    judgment_keys: tuple[str, ...]
    document_ids: tuple[str, ...]
    role: RoleReviewBasis | None = None


def _role_review(
    config: Config,
    opportunity: Opportunity,
    entity: Entity,
    score: OpportunityScore,
    documents: Mapping[str, DocumentVersion],
    texts: Mapping[str, str],
    claims: Sequence[Claim],
    prior_reviews: Sequence[Mapping],
    document_limit: int,
) -> QReview | None:
    """Select a role gap using a named team's original and a separate action record."""
    from ..tools.connectors.academic_portal import campus_root

    willingness = score.dimensions.get(Dimension.WILLINGNESS.value)
    if (
        document_limit < 2
        or willingness is None
        or willingness.anchor is not None
        or any(review.get("role_review") for review in prior_reviews)
    ):
        return None
    cards = [
        card
        for card in coverage_cards(config, opportunity.track)
        if "WIL-TASK" in card.judgment_keys
        and "PUR-PROJECT-FUND" in card.judgment_keys
        and not coverage_blocker(card, entity, opportunity, config, claims=claims)
    ]
    if not cards:
        return None
    # Compare the role-bearing record with the institution's named team page, not a campus name.
    name = util.norm_for_match(entity.canonical_name).casefold()
    primary_unit = util.norm_for_match(entity.primary_unit).casefold()
    if not name:
        return None
    actions = [
        claim
        for claim in claims
        if claim.dimension is Dimension.WILLINGNESS
        and claim.support is Support.SUPPORT
        and claim.reason_code in {RC.R_REVIEW_REQUIRED, RC.R_UNIT_MISMATCH}
        and claim.document_id in texts
        and documents[claim.document_id].doc_type
        in {
            DocType.PROCUREMENT_NOTICE,
            DocType.PROJECT_RECORD,
        }
    ]
    actions.sort(key=lambda claim: documents[claim.document_id].publish_date or "", reverse=True)
    team_pages = [
        doc
        for doc_id, doc in documents.items()
        if doc_id in texts
        and doc.doc_type in {DocType.NEWS, DocType.OTHER}
        and name in util.norm_for_match(doc.title).casefold()
    ]

    def institution(document: DocumentVersion) -> str:
        if opportunity.track is Track.ACADEMIC:
            return campus_root(document.url, config.policy) or ""
        return util.domain_of(document.url) if config.policy.domain_allowed(document.url) else ""

    for claim in actions:
        action = documents[claim.document_id]
        root = institution(action)
        if not root or not util.find_quote(claim.quote, texts[action.document_id]).found:
            continue
        for team in team_pages:
            if institution(team) != root:
                continue
            for label in re.split(r"\s+[-–—|｜]\s+|[-—|｜]", team.title):
                unit = label.strip()
                normalized = util.norm_for_match(unit).casefold()
                if (
                    not 6 <= len(normalized) <= 100
                    or normalized in {name, primary_unit}
                    or name in normalized
                    or unit not in claim.quote
                ):
                    continue
                body = texts[team.document_id]
                start = body.find(unit)
                if start < 0:
                    continue
                quote = body[max(0, start - 34) : start + len(unit) + 36].strip()
                affiliation = team
                # Prefer a profile or team entry that puts the name and unit in one local excerpt.
                for page in team_pages:
                    if institution(page) != root:
                        continue
                    match = re.search(
                        rf"{re.escape(entity.canonical_name)}[^\n]{{0,40}}{re.escape(unit)}",
                        texts[page.document_id],
                    )
                    if match:
                        affiliation, quote = page, match[0]
                        break
                basis = RoleReviewBasis(
                    unit, action.document_id, claim.quote, affiliation.document_id, quote
                )
                return QReview(
                    cards[0], ("WIL-TASK",), (action.document_id, affiliation.document_id), basis
                )
    return None


def plan_q_review(
    config: Config,
    opportunity: Opportunity,
    entity: Entity,
    score: OpportunityScore,
    observations: Sequence[ToolObservation],
    documents: Mapping[str, DocumentVersion],
    claims: Sequence[Claim],
    prior_reviews: Sequence[Mapping],
    read_text: Callable[[str], str | None],
    *,
    cutoff: str,
    document_limit: int,
) -> QReview | None:
    """Prefer the missing dimensions for which the opportunity already has relevant text."""
    missing = {
        row.dimension.value
        for row in score.dimensions.values()
        if row.dimension in _REVIEW_CUES and row.anchor is None and "R_CONFLICT" not in row.notes
    }
    if not missing or document_limit < 1:
        return None

    def version(document_id: str) -> str:
        document = documents[document_id]
        return document.content_fingerprint or document_id

    keys = config.rubric.judgment_keys
    # A check for operating use leaves distinct questions about weaker evidence open.
    examined: dict[str, set[str]] = defaultdict(set)
    for review in prior_reviews:
        for doc_id in review.get("document_ids", ()):
            if doc_id in documents:
                examined[version(doc_id)].update(
                    key for key in review.get("review_keys", ()) if key in keys
                )

    by_doc: dict[str, dict[Dimension, int]] = defaultdict(dict)
    attributed = set()
    for claim in claims:
        if claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT:
            if claim.dimension is Dimension.DIRECTION:
                attributed.add(claim.document_id)
        elif claim.dimension.value in missing and claim.support is Support.SUPPORT:
            by_doc[claim.document_id][claim.dimension] = 1
    document_ids = dict.fromkeys(
        doc_id for obs in reversed(observations) if obs.status.usable for doc_id in obs.document_ids
    )
    # Exact author-affiliation matches distinguish a research abstract from a topic search.
    matched_papers = {
        paper_identity(item)
        for obs in observations
        for item in obs.items
        if item.doc_type is DocType.PAPER
        and (item.identifiers or {}).get("author_affiliation_status") == "matched"
    }
    signals = {}
    reviewed_texts: dict[str, str] = {}
    for doc_id in document_ids:
        doc = documents.get(doc_id)
        if (
            doc is None
            or doc.access_level not in _REVIEW_ACCESS
            or topic_only_abstract(doc)
            or (doc.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"
            or (doc.publish_date and doc.publish_date > cutoff)
        ):
            continue
        linked = (
            doc_id in attributed
            or doc.doc_type is DocType.PAPER
            and paper_identity(doc) in matched_papers
        )
        if doc.access_level is AccessLevel.ABSTRACT and not linked:
            continue
        try:
            body = read_text(doc_id)
        except StoreError:
            continue
        if not body:
            continue
        reviewed_texts[doc_id] = body
        hits = by_doc[doc_id]
        for dimension in map(Dimension, missing):
            if _REVIEW_CUES[dimension].search(body):
                hits[dimension] = hits.get(dimension, 0) + 2
        signals[doc_id] = (hits, linked)

    if config.thresholds.get("budgets.review_followup_slots", 0):
        role_review = _role_review(
            config,
            opportunity,
            entity,
            score,
            documents,
            reviewed_texts,
            claims,
            prior_reviews,
            document_limit,
        )
        if role_review:
            return role_review

    anchor_classes = anchor_fact_classes(config)
    options = []
    for order, card in enumerate(coverage_cards(config, opportunity.track)):
        if coverage_blocker(card, entity, opportunity, config, claims=claims):
            continue
        card_keys = tuple(
            key
            for key in card.judgment_keys
            if key in keys
            and keys[key].dimension in missing
            and keys[key].fact_class in anchor_classes
            and 1 <= keys[key].base_anchor <= 3
        )
        if not card_keys or card_keys == ("DIR-MENTION",):
            continue
        dimensions = {key: Dimension(keys[key].dimension) for key in card_keys}
        ranked = []
        for doc_id, (hits, linked) in signals.items():
            document = documents[doc_id]
            unread_dimensions = {
                dim for key, dim in dimensions.items() if key not in examined[version(doc_id)]
            }
            if not unread_dimensions:
                continue
            relevance = sum(hits.get(dim, 0) for dim in unread_dimensions)
            source_matches = document.source_id in card.source_ids
            if not relevance and not (source_matches and linked):
                continue
            strength = (
                bool(relevance),
                linked,
                relevance,
                source_matches,
                document.access_level is not AccessLevel.ABSTRACT,
            )
            ranked.append((strength, doc_id))
        ranked.sort(key=lambda row: row[0], reverse=True)
        selected = {}
        for _, doc_id in ranked:
            selected.setdefault(version(doc_id), doc_id)
            if len(selected) >= document_limit:
                break
        if not selected:
            continue
        first = next(iter(selected.values()))
        unread_keys = [key for key in card_keys if key not in examined[version(first)]]
        found_dimensions = {dimensions[key] for key in unread_keys}.intersection(signals[first][0])
        reach = sum(
            config.rubric.weight(opportunity.track.value, dim.value)
            * (4 - min(keys[key].base_anchor for key in unread_keys if dimensions[key] == dim))
            for dim in found_dimensions
        )
        already_examined = set.intersection(*(examined[content] for content in selected))
        selected_keys = tuple(key for key in card_keys if key not in already_examined)
        options.append(
            (
                (bool(found_dimensions), signals[first][1], reach, -card.priority, -order),
                QReview(card, selected_keys, tuple(selected.values())),
            )
        )
    return max(options, key=lambda option: option[0])[1] if options else None


def q_review_passages(
    focus: QReview,
    config: Config,
    documents: Mapping[str, DocumentVersion],
    texts: Mapping[str, str],
    claims: Sequence[Claim],
    *,
    limit: int,
    prior_reviews: Sequence[Mapping] = (),
) -> tuple[str, ...]:
    """Pin useful source spans before the ordinary context packer trims full documents."""
    judgments = config.rubric.judgment_keys
    current = [judgments[key] for key in focus.judgment_keys]
    dimensions = {Dimension(judgment.dimension) for judgment in current}
    stronger_keys = {
        key
        for key, previous in judgments.items()
        if any(previous.dimension == target.dimension and previous.base_anchor > target.base_anchor
               for target in current)
    }
    inspected_for_stronger_keys = {
        ref
        for review in prior_reviews
        if stronger_keys.intersection(review.get("review_keys", ()))
        for ref in review.get("inspected_passages", ())
    }
    preferred = []
    for doc_id, document in documents.items():
        text = texts[doc_id]
        if len(text) <= limit or document.access_level is AccessLevel.ABSTRACT:
            continue
        prior_quotes = tuple(
            claim.quote
            for claim in claims
            if claim.document_id == doc_id
            and claim.dimension in dimensions
            and claim.status is not ClaimStatus.ACCEPTED
            and claim.quote
        )
        if focus.role and doc_id == focus.role.team_id:
            prior_quotes = (*prior_quotes, focus.role.team_quote)
        if focus.role and doc_id == focus.role.action_id:
            prior_quotes = (*prior_quotes, focus.role.action_quote)
        candidates = []
        for span in document_passages(doc_id, text, document.identifiers or {}, limit):
            if re.search(r"参考文献|references|bibliography", span.section, re.IGNORECASE):
                continue
            body = text[span.start : span.end]
            prior = any(util.find_quote(quote, body).found for quote in prior_quotes)
            signals = sum(
                bool(_REVIEW_CUES[dim].search(body)) for dim in dimensions if dim in _REVIEW_CUES
            )
            if prior or signals:
                reused = span.passage_id in inspected_for_stronger_keys
                candidates.append(((prior, reused, signals), span.passage_id))
        candidates.sort(key=lambda item: item[0], reverse=True)
        preferred.extend(ref for _, ref in candidates[:2])
    return tuple(preferred)

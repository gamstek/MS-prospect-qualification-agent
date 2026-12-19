"""Select a Q card and existing originals for a focused evidence review."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

from .. import util
from ..academic_papers import paper_identity, topic_only_abstract
from ..config import Card, Config, JudgmentKey
from ..domain import (
    RC,
    AccessLevel,
    Claim,
    ClaimProposal,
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
    WindowStatus,
)
from ..errors import StoreError
from ..evidence.verifier import window_months_for
from ..tools.connectors.procurement import labelled_lot_refs
from .q_coverage import coverage_blocker, coverage_cards
from .reading_passages import document_passages, index_passages
from .verification_recovery import recovery_plan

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

# These questions need a local connection to the person or executing unit. A
# matching source, paper byline or an unrelated rejected claim is insufficient.
_SCOPED_CUES = {
    Dimension.PURCHASING_POWER: re.compile(
        r"经费|专项资金|资金投入|资助金额|拨款|设备费|购置费|研发(?:费用|支出|投入)|"
        r"(?:获批|核定|下达|安排)(?:科研|项目|建设)?资金|"
        r"预算(?:金额|归口|资金|为|共|已|[：:\s]*\d)|(?:采购|项目|专项|设备|研发)预算|"
        r"\b(?:project funding|grant amount|budget allocation|R&D expenditure|equipment budget)\b",
        re.IGNORECASE,
    ),
    Dimension.WILLINGNESS: re.compile(
        r"立项|扩建|新建|改造|技改|扩容|建设任务|采购意向|需求征集|公开招标|启动试点|"
        r"(?:拟|将|计划|启动|负责|承担|推进|获批|正在|实施).{0,14}(?:建设|采购|购置|试点)|"
        r"\b(?:retrofit|expansion|plans? to (?:build|purchase|upgrade)|invitation to tender)\b",
        re.IGNORECASE,
    ),
    Dimension.COMPLIANCE: re.compile(
        r"数据(?:归属|权属|所有权|驻留|留存|存储|出境|出域|访问|许可|授权|使用权)|"
        r"(?:访问|导出|只读|读写|分级|账号)权限|(?:内网|本地|私有化|离线)部署|"
        r"访问控制|审计日志|日志留存|数据不得外传|安全责任人|保密审批|"
        r"\b(?:data (?:ownership|residency|retention)|access (?:rights|control)|"
        r"audit logs?|on-premises deployment)\b",
        re.IGNORECASE,
    ),
}
_BACKGROUND = re.compile(
    r"致谢|鸣谢|感谢|acknowledg(?:e)?ments?|参考文献|references|bibliography|"
    r"通用制度|通用要求|拟供|投标人应|供应商应|产品参数|已结题|已关闭|已截止|"
    r"已验收|已投运|已完工|已取消|终止|废标|中标结果|成交公告|集团合并|合并口径",
    re.IGNORECASE,
)


def _reviewable_key(config: Config, key: JudgmentKey) -> bool:
    """Only offer supporting keys registered at the corresponding low-tier anchor."""
    anchor = config.rubric.anchor(key.dimension, key.base_anchor)
    return bool(
        1 <= key.base_anchor <= 3
        and anchor
        and not anchor.requires_rebuttal
        and key.fact_class in (*anchor.fact_classes, *anchor.any_of)
    )


def _within_window(config: Config, key: JudgmentKey, doc: DocumentVersion, cutoff: date) -> bool:
    if not doc.publish_date:
        return bool(config.thresholds.get("time_windows.allow_undated_evidence", False))
    months = window_months_for(key.fact_class, config)
    return util.in_window(util.parse_date(doc.publish_date), cutoff, months)


def _matches_project(
    opportunity: Opportunity, document: DocumentVersion, body: str, cutoff: str
) -> bool:
    """Avoid transferring a cue from another project or a different notice lot."""
    if opportunity.project_ref and not util.citations_match_project_ref(
        (body,), opportunity.project_ref
    ):
        return False
    if (
        opportunity.project_ref
        or opportunity.lot_ref
        or document.doc_type is DocType.PROCUREMENT_NOTICE
    ):
        refs = {ref.casefold() for ref in util.procurement_project_refs(body)}
        lots = labelled_lot_refs(body)
        if (
            refs - {(opportunity.project_ref or "").casefold()}
            or lots != ({opportunity.lot_ref.casefold()} if opportunity.lot_ref else set())
            or util.deadline_state(util.extract_deadline(body), cutoff) == "expired"
        ):
            return False
    return True


def _scoped_offsets(
    opportunity: Opportunity,
    entity: Entity,
    document: DocumentVersion,
    body: str,
    missing: set[str],
    cutoff: str,
) -> dict[Dimension, int]:
    """Locate cues in the executing party's own sentence for later passage selection.

    Offsets refer to the retained, unnormalized original. They are reading hints
    only. The reader must still cite an original and pass the normal verifier.
    """
    if (
        document.access_level is AccessLevel.ABSTRACT
        or document.doc_type in {DocType.PRODUCT_MANUAL, DocType.STANDARD}
        or _BACKGROUND.search(document.title)
    ):
        return {}
    cues = {dim: cue for dim, cue in _SCOPED_CUES.items() if dim.value in missing}
    if not cues or not any(cue.search(body) for cue in cues.values()):
        return {}
    if not _matches_project(opportunity, document, body, cutoff):
        return {}

    units = (opportunity.execution_unit, *opportunity.unit_aliases)
    if opportunity.track is Track.ACADEMIC:
        units = (entity.canonical_name, *entity.aliases)
        if opportunity.execution_unit and opportunity.execution_unit != entity.primary_unit:
            units += (opportunity.execution_unit,)
    elif opportunity.site:
        units = (opportunity.site,)
    names = tuple(util.norm_for_match(name).casefold() for name in units if name)
    offsets = {}
    sentences = re.compile(r"[^。！？；;\n]+")
    for section in index_passages(document.document_id, body, [], len(body)):
        if _BACKGROUND.search(section.section):
            continue
        for sentence in sentences.finditer(body, section.start, section.end):
            line = sentence[0]
            matches = {dim: match for dim, cue in cues.items() if (match := cue.search(line))}
            if not matches or _BACKGROUND.search(line):
                continue
            normalized = util.norm_for_match(line).casefold()
            if not any(name and name in normalized for name in names):
                continue
            for dim, match in matches.items():
                offsets.setdefault(dim, sentence.start() + match.start())
            if len(offsets) == len(cues):
                return offsets
    return offsets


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
    cue_offsets: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    lead: SavedLead | None = None


def _role_review(
    config: Config,
    opportunity: Opportunity,
    entity: Entity,
    documents: Mapping[str, DocumentVersion],
    texts: Mapping[str, str],
    claims: Sequence[Claim],
    prior_reviews: Sequence[Mapping],
    document_limit: int,
    cutoff: date,
) -> QReview | None:
    """Select a role gap using a named team's original and a separate action record."""
    from ..tools.connectors.academic_portal import campus_root

    task = config.rubric.judgment_keys.get("WIL-TASK")
    if (
        document_limit < 2
        or task is None
        or not _reviewable_key(config, task)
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
        if not _within_window(config, task, action, cutoff):
            continue
        if not _matches_project(opportunity, action, texts[action.document_id], cutoff.isoformat()):
            continue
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
    passage_limit: int | None = None,
) -> QReview | None:
    """Prefer the missing dimensions for which the opportunity already has relevant text."""
    missing = {
        row.dimension.value
        for row in score.dimensions.values()
        if row.anchor is None and "R_CONFLICT" not in row.notes
    }
    if (
        opportunity.window_status.closed
        or opportunity.window_status is WindowStatus.CLOSED_PENDING_RESULT
        or util.deadline_state(opportunity.window_deadline, cutoff) == "expired"
    ):
        missing.difference_update(dim.value for dim in _SCOPED_CUES)
    as_of = util.parse_date(cutoff)
    if (
        not missing
        or document_limit < 1
        or not as_of
        or (entity.run_id, entity.entity_id) != (opportunity.run_id, opportunity.entity_id)
        or (score.run_id, score.opportunity_id) != (opportunity.run_id, opportunity.opportunity_id)
    ):
        return None
    claims = [
        claim
        for claim in claims
        if claim.run_id == opportunity.run_id
        and claim.opportunity_id == opportunity.opportunity_id
        and claim.entity_id == opportunity.entity_id
    ]
    observations = [
        obs
        for obs in observations
        if obs.run_id == opportunity.run_id and obs.opportunity_id == opportunity.opportunity_id
    ]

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
        elif (
            claim.dimension in _REVIEW_CUES
            and claim.dimension.value in missing
            and claim.support is Support.SUPPORT
        ):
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
    offsets: dict[str, dict[Dimension, int]] = {}
    reviewed_texts: dict[str, str] = {}
    for doc_id in document_ids:
        doc = documents.get(doc_id)
        if (
            doc is None
            or doc.run_id != opportunity.run_id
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
        if not body or not body.strip():
            continue
        reviewed_texts[doc_id] = body
        hits = by_doc[doc_id]
        for dimension, cue in _REVIEW_CUES.items():
            if dimension.value in missing and cue.search(body):
                hits[dimension] = hits.get(dimension, 0) + 2
        offsets[doc_id] = _scoped_offsets(opportunity, entity, doc, body, missing, cutoff)
        for dimension in offsets[doc_id]:
            hits[dimension] = 2
        signals[doc_id] = (hits, linked)

    if Dimension.WILLINGNESS.value in missing and config.thresholds.get(
        "budgets.review_followup_slots", 0
    ):
        role_review = _role_review(
            config,
            opportunity,
            entity,
            documents,
            reviewed_texts,
            claims,
            prior_reviews,
            document_limit,
            as_of,
        )
        if role_review:
            return role_review

    lead_candidates: dict[str, list[SavedLead]] = defaultdict(list)
    for doc_id, body in reviewed_texts.items():
        document = documents[doc_id]
        if (
            document.source_id not in config.sources
            or not config.policy.domain_allowed(document.url)
            or _BACKGROUND.search(document.title)
            or not _matches_project(opportunity, document, body, cutoff)
            or (not opportunity.project_ref and util.procurement_project_refs(body))
            or (not opportunity.lot_ref and labelled_lot_refs(body))
        ):
            continue
        leads = tuple(saved_leads(document, body, entity, opportunity, missing))
        if not leads:
            continue
        spans = document_passages(
            doc_id, body, document.identifiers or {}, passage_limit or len(body)
        )
        for lead in leads:
            old_cue = _REVIEW_CUES.get(lead.dimension) or _SCOPED_CUES.get(lead.dimension)
            if (old_cue and old_cue.search(lead.excerpt)) or _BACKGROUND.search(lead.excerpt):
                continue
            if not any(
                span.start <= lead.start < lead.end <= span.end
                and not _BACKGROUND.search(span.section)
                for span in spans
            ):
                continue
            lead_candidates[doc_id].append(lead)

    repairs = recovery_plan(config, opportunity, score, claims)

    def actionable(doc_id: str, allowed: tuple[str, ...]) -> bool:
        for key in allowed:
            dimension = Dimension(keys[key].dimension)
            repair = repairs.get(dimension)
            if not repair or repair.document_id != doc_id:
                continue
            if key in repair.keys or repair.action in {"quote", "classify"}:
                return True
        return False

    options = []
    for order, card in enumerate(coverage_cards(config, opportunity.track)):
        if coverage_blocker(card, entity, opportunity, config, claims=claims):
            continue
        card_keys = tuple(
            key
            for key in card.judgment_keys
            if key in keys and keys[key].dimension in missing and _reviewable_key(config, keys[key])
        )
        if not card_keys or card_keys == ("DIR-MENTION",):
            continue
        for doc_id, leads in lead_candidates.items():
            document = documents[doc_id]
            if document.source_id not in card.source_ids:
                continue
            for lead in leads:
                available_keys = tuple(
                    key for key in card_keys
                    if key in lead.judgment_keys
                    and keys[key].dimension == lead.dimension.value
                    and key not in examined[version(doc_id)]
                    and _within_window(config, keys[key], document, as_of)
                )
                if not available_keys:
                    continue
                reach = config.rubric.weight(opportunity.track.value, lead.dimension.value) * (
                    4 - min(keys[key].base_anchor for key in available_keys)
                )
                options.append(
                    (
                        (True, signals[doc_id][1], actionable(doc_id, available_keys),
                         True, reach, True, -card.priority, -order),
                        QReview(card, available_keys, (doc_id,), lead=lead),
                    )
                )
        dimensions = {key: Dimension(keys[key].dimension) for key in card_keys}
        ranked = []
        for doc_id, (hits, linked) in signals.items():
            document = documents[doc_id]
            unread = tuple(
                key
                for key, dim in dimensions.items()
                if key not in examined[version(doc_id)]
                and (
                    dim in _REVIEW_CUES
                    or dim in offsets[doc_id]
                    and _within_window(config, keys[key], document, as_of)
                )
            )
            unread_dimensions = {dimensions[key] for key in unread}
            if not unread_dimensions:
                continue
            relevance = sum(hits.get(dim, 0) for dim in unread_dimensions)
            source_matches = document.source_id in card.source_ids
            if not relevance and not (source_matches and linked):
                continue
            strength = (
                bool(relevance),
                linked,
                actionable(doc_id, unread),
                relevance,
                source_matches,
                document.access_level is not AccessLevel.ABSTRACT,
            )
            ranked.append((strength, doc_id, unread))
        ranked.sort(key=lambda row: row[0], reverse=True)
        selected = {}
        if not ranked:
            continue
        _, first, unread_keys = ranked[0]
        scoped_keys = {key for key in unread_keys if dimensions[key] in _SCOPED_CUES}
        for _, doc_id, unread in ranked:
            # The reader receives one shared allowlist for the entire packet.
            if scoped_keys != {key for key in unread if dimensions[key] in _SCOPED_CUES}:
                continue
            selected.setdefault(version(doc_id), doc_id)
            if len(selected) >= document_limit:
                break
        found_dimensions = {dimensions[key] for key in unread_keys}.intersection(signals[first][0])
        reach = sum(
            config.rubric.weight(opportunity.track.value, dim.value)
            * (4 - min(keys[key].base_anchor for key in unread_keys if dimensions[key] == dim))
            for dim in found_dimensions
        )
        already_examined = set.intersection(*(examined[content] for content in selected))
        selected_keys = tuple(
            key
            for key in card_keys
            if key in scoped_keys
            or (
                dimensions[key] in _REVIEW_CUES
                and key not in already_examined
                and (not scoped_keys or dimensions[key] in found_dimensions)
            )
        )
        pinned = {
            doc_id: tuple(
                offset for dim, offset in offsets[doc_id].items() if dim in found_dimensions
            )
            for doc_id in selected.values()
            if scoped_keys
        }
        options.append(
            (
                (
                    bool(found_dimensions),
                    signals[first][1],
                    actionable(first, selected_keys),
                    False,
                    reach,
                    bool(scoped_keys and documents[first].source_id in card.source_ids),
                    -card.priority,
                    -order,
                ),
                QReview(card, selected_keys, tuple(selected.values()), cue_offsets=pinned),
            )
        )
    return max(options, key=lambda option: option[0])[1] if options else None


def rejection_passages(
    document: DocumentVersion, text: str, claim: Claim, *, limit: int = 1200,
) -> tuple[str, ...]:
    """Pin one passage containing the uniquely located original sentence."""
    quote = claim.quote
    if (document.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
            or not quote or claim.additional_citations):
        return ()
    start = text.find(quote)
    if start < 0 or text.find(quote, start + 1) >= 0:
        return ()
    return tuple(
        span.passage_id
        for span in document_passages(document.document_id, text, document.identifiers or {}, limit)
        if span.start <= start and start + len(quote) <= span.end
    )[:1]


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
    current = [
        judgments[key]
        for key in focus.judgment_keys
        if key in focus.card.judgment_keys
        and key in judgments
        and _reviewable_key(config, judgments[key])
    ]
    if not current or limit < 1:
        return ()
    dimensions = {Dimension(judgment.dimension) for judgment in current}
    stronger_keys = {
        key
        for key, previous in judgments.items()
        if any(
            previous.dimension == target.dimension and previous.base_anchor > target.base_anchor
            for target in current
        )
    }
    inspected_for_stronger_keys = {
        ref
        for review in prior_reviews
        if stronger_keys.intersection(review.get("review_keys", ()))
        for ref in review.get("inspected_passages", ())
    }
    preferred = []
    for doc_id, document in documents.items():
        text = texts.get(doc_id, "")
        if focus.lead and doc_id in focus.document_ids:
            return tuple(
                span.passage_id
                for span in document_passages(doc_id, text, document.identifiers or {}, limit)
                if span.start <= focus.lead.start < focus.lead.end <= span.end
            )
        if (
            doc_id not in focus.document_ids
            or len(text) <= limit
            or document.access_level not in {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT}
        ):
            continue
        prior_quotes = tuple(
            claim.quote
            for claim in claims
            if claim.document_id == doc_id
            and claim.dimension in dimensions
            and claim.dimension in _REVIEW_CUES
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
            pinned = sum(
                span.start <= offset < span.end for offset in focus.cue_offsets.get(doc_id, ())
            )
            signals = sum(
                bool(_REVIEW_CUES[dim].search(body)) for dim in dimensions if dim in _REVIEW_CUES
            )
            if not focus.cue_offsets and not focus.role and not _BACKGROUND.search(span.section):
                signals += sum(
                    bool(cue.search(body)) for dim, cue in _SCOPED_CUES.items() if dim in dimensions
                )
            if pinned or prior or signals:
                reused = span.passage_id in inspected_for_stronger_keys
                candidates.append(((pinned, prior, reused, signals), span.passage_id))
        candidates.sort(key=lambda item: item[0], reverse=True)
        preferred.extend(ref for _, ref in candidates[:2])
    return tuple(preferred)


# --------------------------------------------------------------------------- #
# saved-original lead adaptation (merged from lead_review.py)
# --------------------------------------------------------------------------- #
_LEAD_CHARS = re.compile(r"字符 (\d+)–(\d+)$")
_LEAD_CLAUSE = re.compile(r"(?:[^，,\n]|(?<=\d),(?=\d))+")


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
):
    """Yield local, attributable excerpts from this opportunity's retained original."""
    if (
        document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
        or document.doc_type in {DocType.PAPER, DocType.PRODUCT_MANUAL, DocType.STANDARD}
        or (document.identifiers or {}).get("candidate_scope") == "institution_lead"
    ):
        return
    # Load after runtime and reporting packages finish initializing.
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
        location = _LEAD_CHARS.search(signal.locator)
        if location is None:
            continue
        start, end = int(location[1]) - 1, int(location[2])
        if start < 0 or text[start:end] != signal.excerpt:
            continue
        signal_keys = set(review_keys(signal.dimension, signal.excerpt))
        for clause in _LEAD_CLAUSE.finditer(signal.excerpt):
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

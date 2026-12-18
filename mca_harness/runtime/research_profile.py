"""Opportunity-local context and validation for rewriting a host search query."""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .. import util
from ..academic_papers import paper_identity
from ..domain import (
    AccessLevel,
    ActionProposal,
    Claim,
    ClaimStatus,
    Dimension,
    DocType,
    DocumentVersion,
    RC,
    Support,
    Track,
)
from ..evidence.gap import G_MISSING_DIMENSION, G_QUALIFICATION_PENDING, G_WINDOW_UNKNOWN
from ..tools.connectors.academic_portal import campus_root, publisher_matches
from .gap_search import GapSearch, build_gap_search, scoped_originals
from .query_guard import MAX_QUERY_CHARS

if TYPE_CHECKING:
    from ..config import Card, Config
    from .context import PlanningContext


_SEPARATORS = re.compile(r"[,，、;；|／/。\n]+")
_QUERY_PART = r'"[^"\n]+"|[^\s"]+'
_QUERY = re.compile(rf'(?:{_QUERY_PART})(?:\s+(?:{_QUERY_PART}))*')
_QUERY_TERMS = re.compile(_QUERY_PART)
_CJK_PHRASE = re.compile(r"[\u3400-\u9fff]+(?: [\u3400-\u9fff]+)*")
_SENSITIVE = re.compile(
    r"@|[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
    r"|联系方式|私人地址|手机号|联系电话|电子邮件|微信号|身份证|密钥|密码|内网|机密"
    r"|\b(?:api[ _-]?key|access[ _-]?token|password|secret|bearer|sk-[\w-]{8,})\b"
    r"|(?<!\d)(?:\d{17}[\dXx]|\d{3,4}[- ]\d{7,8})(?!\d)",
    re.I,
)
_DOI = re.compile(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", re.I)
_PROJECT_LABEL = re.compile(
    r"(?:项目编号|课题编号|采购编号|立项编号|项目号|课题号|标包编号|批准号)"
    r"\s*[:：]?\s*([A-Za-z0-9][A-Za-z0-9_-]{4,35})(?![A-Za-z0-9_-])"
)
_STOCK_LABEL = re.compile(r"(?:证券代码|股票代码)\s*[:：]?\s*(\d{6})(?!\d)")
_DOMAIN = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,24}")
_INK = re.compile(r"[A-Za-z0-9\u3400-\u9fff]")
_SEARCH_SYNTAX = re.compile(r"[:=\"<>*]|(?:^|\s)(?:AND|OR|NOT)\b|(?:^|\s)-\S")
_SCOPE_TERM = re.compile(
    r"(?<![a-z0-9])S\d{2}(?![a-z0-9])|(?:标包|包号|标段)\s*[A-Z]*[-_]?\s*\d"
    r"|(?:第[一二三四五六七八九十百\d]+(?:标?包|标段)|(?:标包|标段)[一二三四五六七八九十百])"
    r"|(?<![a-z0-9])\d{6}(?![a-z0-9])",
    re.I,
)

# These are search hypotheses and vocabulary examples. They never become ledger facts.
_MATERIAL_METHODS = (
    (r"高分子|聚合物|塑料|树脂|连接器|polymer|resin", ("可靠性验证", "耐老化测试", "流变测试")),
    (r"电池|电解质|锂|电极|battery|electrolyte", ("阻抗谱", "离子电导率", "循环寿命")),
    (r"催化|吸附|多孔|分子筛|catalys|porous", ("比表面积", "吸附等温线", "催化性能")),
    (r"涂层|薄膜|coating|thin film", ("膜厚测试", "附着力", "盐雾测试")),
    (r"合金|热处理|金属|alloy|heat treatment", ("硬度测试", "金相分析", "拉伸试验")),
    (r"陶瓷|粉体|浆料|ceramic|powder|slurry", ("粒径分布", "烧结收缩", "致密度")),
)
_METHOD_CARDS = frozenset(
    {
        "Q02",
        "Q03",
        "Q04",
        "Q10",
        "Q13",
        "Q17",
        "Q18",
        "Q19",
        "Q20",
        "Q21",
        "Q22",
        "Q23",
        "Q26",
        "Q28",
    }
)
_TASK_TERMS = {
    "Q03": ("实验方法", "作者贡献", "补充材料", "制样记录"),
    "Q04": ("上机记录", "委托检测", "送样台账", "预约记录"),
    "Q05": ("立项公告", "获批公示", "拨款", "设备费", "执行期"),
    "Q09": ("年度报告", "研发费用表", "专项预算", "募集资金"),
    "Q10": ("试样", "试样验证", "配方迭代", "试验报告", "检测报告"),
    "Q12": ("建设进展", "现场验收", "中试验证"),
    "Q13": ("留样复测", "检测记录", "批次放行"),
    "Q14": ("采购公告", "招标公告", "采购意向", "技术参数"),
    "Q15": ("成交公告", "更正公告", "撤销公告", "合同公告"),
    "Q26": ("委外检测", "委托检测", "验收公告", "已委外", "验收"),
    "Q28": ("试样", "运行台账", "检测记录", "委外检测"),
}
# Alternate business wording reviewed for specific questions. These are discovery terms only.
_BUSINESS_PHRASES = {
    "Q03": ("样品制备", "作者分工", "实验方法附录"),
    "Q05": ("立项公示", "项目获批公告"),
    "Q09": ("年报", "研发支出明细"),
    "Q10": ("样品测试", "检验报告", "试样检测报告", "test report"),
    "Q13": ("留样复检", "批次放行记录"),
    "Q14": ("招采公告", "采购需求公示"),
    "Q26": ("第三方检测", "外包检测", "项目验收公告"),
    "Q28": ("实验运行记录", "样品流转记录"),
}
_ANCHOR_CARDS = {
    "official_domain": frozenset({"Q04", "Q08", "Q10", "Q12", "Q13", "Q14", "Q24", "Q26", "Q28"}),
    "doi": frozenset({"Q02", "Q03", "Q04", "Q05", "Q06", "Q26"}),
    "project_ref": frozenset({"Q05", "Q07", "Q12", "Q14", "Q15", "Q25", "Q26", "Q27", "Q30"}),
    "stock_code": frozenset({"Q08", "Q09", "Q12", "Q25", "Q26", "Q27"}),
}
_HARD_GAPS = {G_QUALIFICATION_PENDING, G_WINDOW_UNKNOWN, RC.R_CONFLICT,
              RC.R_DEVICE_TABLE_REQUIRED, RC.R_REVIEW_REQUIRED}


def _safe(value: str) -> bool:
    return not (
        _SENSITIVE.search(value)
        or util.contains_pii(value)
        or "://" in value
        or any(not (char.isprintable() or char in "\u00a0\u3000") for char in value)
    )


def _parts(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        return ()
    parts = (util.norm_text(part) for part in _SEPARATORS.split(value))
    return tuple(
        part for part in parts if 1 < len(part) <= 80 and _safe(part) and _INK.search(part)
    )


@dataclass(frozen=True)
class SearchAnchor:
    kind: str
    value: str
    claim_id: str
    document_id: str
    evidence_date: str | None


@dataclass(frozen=True)
class ResearchProfile:
    """Input hints, inferred methods, and local evidence-backed search anchors."""

    inputs: tuple[tuple[str, str], ...]
    hypotheses: tuple[str, ...]
    anchors: tuple[SearchAnchor, ...]
    as_of: str
    gap_search: tuple[GapSearch, ...] = ()
    gap_original_claim_ids: frozenset[str] = frozenset()
    direction_basis: tuple[str, str] | None = None
    prefer_missing: bool = False

    def to_payload(self) -> dict:
        """Project bounded rows for the planner, with attribution and status."""
        return {
            "as_of": self.as_of,
            "input_hints": [{"field": field, "term": term} for field, term in self.inputs],
            "hypotheses": [
                {"origin": "material_method_vocabulary", "term": term} for term in self.hypotheses
            ],
            "verified_search_anchors": [
                {**vars(anchor), "cards": sorted(_ANCHOR_CARDS[anchor.kind])}
                for anchor in self.anchors
            ],
        }


def build_research_profile(ctx: PlanningContext, config: Config | None = None) -> ResearchProfile:
    """Collect a bounded projection without changing the entity or opportunity.

    Args:
        ctx: Current opportunity context, including evidence references and cutoff.
        config: Runtime configuration for checking official publisher URLs.

    Returns:
        Search-only hints and hypotheses, plus independently scoped anchors.
    """
    attrs = ctx.entity.attrs or {}
    hints = {
        "material_direction": ctx.entity.material_direction or attrs.get("main_direction"),
        "sub_direction": attrs.get("sub_direction"),
        "representative_products": attrs.get("representative_products"),
        "sample": attrs.get("sample"),
        "instrument": attrs.get("instrument"),
        "project_ref": ctx.opportunity.project_ref,
        "stock_code": attrs.get("stock_code"),
    }
    inputs = tuple((field, value) for field, raw in hints.items() for value in _parts(raw)[:3])
    material = " ".join(
        term
        for field, term in inputs
        if field
        in {
            "material_direction",
            "sub_direction",
            "representative_products",
        }
    )
    methods = tuple(
        dict.fromkeys(
            term
            for pattern, terms in _MATERIAL_METHODS
            if re.search(pattern, material, re.I)
            for term in terms
        )
    )
    anchors = _verified_anchors(ctx, config)
    targets = build_gap_search(ctx, config) if config else ()
    if not targets:
        return ResearchProfile(inputs, methods[:6], anchors, ctx.run.cutoff_date)
    originals = scoped_originals(
        ctx.claims, {doc.document_id: doc for doc in ctx.documents}, ctx.opportunity,
        ctx.run.cutoff_date, config=config,
    )
    original_ids = frozenset(claim.claim_id for claim, _ in originals)
    if ctx.opportunity.project_ref:
        # A dimension-specific term must travel with the existing verified project identifier.
        project_cards = {
            card_id for anchor in anchors
            if anchor.kind == "project_ref" and anchor.claim_id in original_ids
            for card_id in _ANCHOR_CARDS[anchor.kind]
        }
        targets = tuple(
            replace(target, routes=routes)
            for target in targets
            if (routes := tuple(route for route in target.routes if route[0] in project_cards))
        )
    basis_by_dimension = {claim.dimension: (claim.claim_id, doc.document_id)
                          for claim, doc in originals}
    targets = tuple(replace(target, basis=basis_by_dimension.get(target.dimension))
                    for target in targets)
    direction = next(((claim.claim_id, doc.document_id) for claim, doc in reversed(originals)
                      if claim.dimension is Dimension.DIRECTION and claim.support is Support.SUPPORT
                      and claim.judgment_key not in {"DIR-IDENTITY", "DIR-MENTION"}
                      and claim.validated_anchor
                      and (not ctx.current_scored_claim_ids
                           or claim.claim_id in ctx.current_scored_claim_ids)), None)
    prefer_missing = bool(direction and not any(
        gap.status == "open" and gap.run_id == ctx.run.run_id
        and gap.opportunity_id == ctx.opportunity.opportunity_id
        and (gap.reason_code in _HARD_GAPS or (gap.reason_code == G_MISSING_DIMENSION
             and gap.dimension is Dimension.DIRECTION)) for gap in ctx.gaps
    ))
    return ResearchProfile(inputs, methods[:6], anchors, ctx.run.cutoff_date,
                           targets, original_ids, direction, prefer_missing)


def _verified_anchors(ctx: PlanningContext, config: Config | None) -> tuple[SearchAnchor, ...]:
    opp = ctx.opportunity
    entity = ctx.entity
    if entity.identity_status == "ambiguous" or entity.entity_id != opp.entity_id:
        return ()
    units = {util.norm_for_match(opp.execution_unit).casefold()}
    if not opp.parent_opportunity_id:
        units.add(util.norm_for_match(entity.primary_unit).casefold())
    units.discard("")
    documents = {doc.document_id: doc for doc in ctx.documents}
    cutoff = util.parse_date(ctx.run.cutoff_date)
    anchors: dict[tuple[str, str], SearchAnchor] = {}
    claims = [
        claim
        for claim in ctx.claims
        if claim.run_id == ctx.run.run_id
        and claim.opportunity_id == opp.opportunity_id
        and claim.entity_id == entity.entity_id
    ]
    conflicted = {claim.judgment_key for claim in claims if claim.status is ClaimStatus.CONFLICT}
    superseded = {claim.supersedes for claim in claims if claim.status is ClaimStatus.ACCEPTED}
    for claim in reversed(claims):
        if (
            claim.status is not ClaimStatus.ACCEPTED
            or claim.support is not Support.SUPPORT
            or claim.judgment_key in conflicted
            or claim.claim_id in superseded
            or util.norm_for_match(claim.applicable_unit).casefold() not in units
            or not claim.quote
            or not claim.locator
            or claim.claim_scope == "group"
        ):
            continue
        doc = documents.get(claim.document_id)
        if (
            doc is None
            or doc.run_id != ctx.run.run_id
            or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or (doc.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"
        ):
            continue
        dates = [util.parse_date(value) for value in (doc.publish_date, doc.event_date) if value]
        if any(day is None or (cutoff and day > cutoff) for day in dates):
            continue
        values = _anchor_values(ctx, config, claim, doc)
        for kind, value in values:
            if _safe(value):
                anchors.setdefault(
                    (kind, value.casefold()),
                    SearchAnchor(
                        kind,
                        value,
                        claim.claim_id,
                        doc.document_id,
                        doc.publish_date or doc.event_date,
                    ),
                )
        if len(anchors) >= 6:
            break
    return tuple(anchors.values())[:6]


def _anchor_values(
    ctx: PlanningContext,
    config: Config | None,
    claim: Claim,
    doc: DocumentVersion,
) -> list[tuple[str, str]]:
    values: list[tuple[str, str]] = []
    opp, entity = ctx.opportunity, ctx.entity
    if doc.doc_type is DocType.PAPER and entity.track is Track.ACADEMIC:
        if _DOI.fullmatch(doi := paper_identity(doc)):
            values.append(("doi", doi))
    quotes = "\n".join(citation.quote for citation in claim.citations if citation.locator)
    project = str(opp.project_ref or "")
    project_refs = {value.casefold() for value in _PROJECT_LABEL.findall(quotes)}
    if (
        project
        and project.casefold() in project_refs
        and doc.doc_type in {DocType.PROJECT_RECORD, DocType.PROCUREMENT_NOTICE, DocType.NEWS}
    ):
        values.append(("project_ref", project))
    stock = str((entity.attrs or {}).get("stock_code") or "")
    if (
        entity.track is Track.INDUSTRY
        and not opp.parent_opportunity_id
        and doc.doc_type is DocType.ANNUAL_REPORT
        and stock in _STOCK_LABEL.findall(quotes)
        and util.norm_for_match(doc.publisher) == util.norm_for_match(entity.canonical_name)
    ):
        values.append(("stock_code", stock))
    if config is not None and claim.judgment_key == "DIR-IDENTITY":
        unit = opp.execution_unit if opp.parent_opportunity_id else entity.primary_unit
        host = util.domain_of(doc.url)
        if (
            unit
            and _DOMAIN.fullmatch(host)
            and config.policy.domain_allowed(doc.url)
            and publisher_matches(unit, "", publisher=doc.publisher)
            and (
                (doc.source_id in {"S29", "S33"} and campus_root(doc.url, config.policy))
                or (
                    entity.track is Track.INDUSTRY
                    and host in (config.policy.get("first_party_publishers", ()) or ())
                )
            )
        ):
            values.append(("official_domain", f"site:{host}"))
    return values


def search_vocabulary(card: Card) -> tuple[str, ...]:
    """Return search terms already supported by this card's task and templates."""
    terms = list(_TASK_TERMS.get(card.card_id, ()))
    terms.extend(_BUSINESS_PHRASES.get(card.card_id, ()))
    terms.extend(_parts(card.task))
    for template in card.query_templates.values():
        plain = re.sub(r"[“\"‘']?\{\w+\}[”\"’']?", " ", template)
        terms.extend(_parts(plain.replace(" + ", " / ").strip(" +")))
    return tuple(dict.fromkeys(terms))


@dataclass(frozen=True)
class QueryAudit:
    mode: str
    reason: str
    term_origins: tuple[str, ...] = ()
    suggested_sha256: str | None = None
    verified_anchor: bool = False
    normalizations: tuple[str, ...] = ()
    accepted_query_sha256: str | None = None


@dataclass
class QueryAction(ActionProposal):
    """Host-only audit metadata, kept out of model wire input and task parameters."""

    query_audit: QueryAudit | None = None


def query_fingerprint(value: object) -> str | None:
    """Hash query text without persisting it, including malformed model output."""
    if isinstance(value, str):
        return util.sha256_bytes(value.encode("utf-8", "surrogatepass"))
    return None


def public_rewrite_summary(value: object, queries: Iterable[object]) -> str:
    """Keep a public rationale while removing any echoed first-search query."""
    if not isinstance(value, str) or not value:
        return ""
    summary = util.public_event_text(value, sys.maxsize)
    normalized_summary = util.norm_text(summary)
    scrubbed = util.public_event_text(normalized_summary, sys.maxsize)
    if scrubbed != normalized_summary:
        summary = scrubbed
    for query in queries:
        if not isinstance(query, str) or not query.strip():
            continue
        normalized = util.norm_text(query)
        if not (_safe(query) and _safe(normalized)):
            # Unlabelled fragments of a sensitive suggestion cannot be reliably scrubbed.
            return ""
        if normalized:
            # Use the normalized form only when a match requires redacting the text.
            redacted, count = re.subn(
                re.escape(normalized), "[查询词已省略]", util.norm_text(summary), flags=re.I,
            )
            if count:
                summary = redacted
    return summary


_MatchedTerm = tuple[str, frozenset[str], bool]


def _match_query_terms(
    text: str, vocabulary: dict[str, set[str]],
) -> tuple[_MatchedTerm, ...] | str:
    """Match complete registered phrases and reject competing complete parses.

    CJK whitespace may change within one registered phrase. Quotes keep an entire phrase
    together, and exact phrase boundaries take precedence over repaired spacing. Equal-cost
    interpretations with different phrase boundaries return an ambiguity reason.
    """
    parts = _QUERY_TERMS.findall(text)
    compact: dict[str, list[str]] = {}
    for phrase in vocabulary:
        if _CJK_PHRASE.fullmatch(phrase) and not vocabulary[phrase] & _ANCHOR_CARDS.keys():
            compact.setdefault(phrase.replace(" ", ""), []).append(phrase)
    width = max((len(phrase.split()) for phrase in vocabulary), default=1)
    width = max(width, max(map(len, compact), default=1))
    paths: list[list[tuple[_MatchedTerm, ...]]] = [[] for _ in parts] + [[()]]
    costs = [len(parts) + 1] * len(parts) + [0]
    for start in range(len(parts) - 1, -1, -1):
        quoted = parts[start].startswith('"')
        for end in range(start + 1, min(len(parts), start + width) + 1):
            if end > start + 1 and (quoted or parts[end - 1].startswith('"')):
                break
            if not paths[end]:
                continue
            phrase = " ".join(parts[start:end]).strip('"').strip()
            key = phrase.casefold()
            keys = (key,) if key in vocabulary else ()
            if not keys and _CJK_PHRASE.fullmatch(key):
                keys = tuple(compact.get(key.replace(" ", ""), ()))
            for option in keys:
                repaired = option != key
                cost = costs[end] + repaired
                if cost > costs[start]:
                    continue
                if cost < costs[start]:
                    costs[start] = cost
                    paths[start] = []
                rendered = option if repaired else phrase
                entry = (f'"{rendered}"' if quoted else rendered,
                         frozenset(vocabulary[option]), repaired)
                remaining = 2 - len(paths[start])
                paths[start].extend((entry, *tail) for tail in paths[end][:remaining])
                if len(paths[start]) == 2:
                    break
            if costs[start] == 0 and len(paths[start]) == 2:
                break
    if len(paths[0]) > 1:
        return "ambiguous_term"
    return paths[0][0] if paths[0] else "ungrounded_term"


def validate_query_rewrite(
    query: object,
    ctx: PlanningContext,
    card: Card,
    profile: ResearchProfile,
) -> tuple[str, QueryAudit]:
    """Accept bounded, scoped discovery terms for the host's unchanged Q card.

    Args:
        query: Untrusted model query text.
        ctx: Current opportunity and selected subject.
        card: Host-selected card whose question and routing are fixed.
        profile: Input and evidence projection for this opportunity.

    Returns:
        Usable query and enum-only audit data, or an empty query to use the template.
    """
    digest = query_fingerprint(query)

    def reject(reason: str) -> tuple[str, QueryAudit]:
        return "", QueryAudit("template_fallback", reason, ("card_template",), digest)

    if not isinstance(query, str) or not query.strip():
        return reject("missing_query")
    if len(query) > MAX_QUERY_CHARS:
        return reject("query_too_long")
    text = util.norm_text(query)
    if not (_safe(query) and _safe(text)):
        return reject("sensitive_query")
    if (not text or not _QUERY.fullmatch(text) or ctx.entity.identity_status == "ambiguous"
            or ctx.entity.entity_id != ctx.opportunity.entity_id):
        return reject("malformed_or_ambiguous")
    subject = (
        ctx.opportunity.execution_unit
        if ctx.opportunity.parent_opportunity_id
        else (ctx.entity.canonical_name)
    )
    vocabulary: dict[str, set[str]] = {}

    def allow(value: str, origin: str) -> None:
        normalized = util.norm_text(value)
        if not normalized or not (_safe(value) and _safe(normalized)):
            return
        if origin not in _ANCHOR_CARDS and (
            _SEARCH_SYNTAX.search(normalized) or _SCOPE_TERM.search(normalized)
            or _DOI.search(normalized) or _PROJECT_LABEL.search(normalized)
        ):
            return
        vocabulary.setdefault(normalized.casefold(), set()).add(origin)

    for term in search_vocabulary(card):
        allow(term, "card_task")
    for target in profile.gap_search:
        if any(card_id == card.card_id for card_id, _ in target.routes):
            for term in target.terms:
                allow(term, "dimension_gap")
    for field, term in profile.inputs:
        if field not in {"project_ref", "stock_code"}:
            allow(term, field)
    if card.card_id in _METHOD_CARDS:
        for method in profile.hypotheses:
            allow(method, "material_hypothesis")
    for value in (ctx.entity.primary_unit, ctx.opportunity.execution_unit):
        if value:
            allow(value, "input_unit")
    allow(subject, "input_subject")
    for anchor in profile.anchors:
        if card.card_id in _ANCHOR_CARDS[anchor.kind]:
            allow(anchor.value, anchor.kind)

    matched = _match_query_terms(text, vocabulary)
    if isinstance(matched, str):
        return reject(matched)
    origins = {origin for _, term_origins, _ in matched for origin in term_origins}
    strong = bool(origins & _ANCHOR_CARDS.keys())
    if ctx.opportunity.parent_opportunity_id and "input_subject" not in origins:
        if "project_ref" not in origins:
            return reject("missing_execution_scope")
    if not strong and "input_subject" not in origins:
        return reject("missing_subject_anchor")
    if not origins & {"card_task", "dimension_gap"}:
        return reject("missing_task_term")
    if "dimension_gap" in origins:
        gap_terms = {term.strip('"').casefold() for term, kinds, _ in matched
                     if "dimension_gap" in kinds}
        if len(gap_terms) != 1:
            return reject("mixed_gap_search_terms")
        if "input_subject" not in origins:
            return reject("missing_gap_search_subject")
        verified = {anchor.value.casefold() for anchor in profile.anchors
                    if anchor.claim_id in profile.gap_original_claim_ids}
        if any(term.strip('"').casefold() not in verified
               for term, kinds, _ in matched if kinds & _ANCHOR_CARDS.keys()):
            return reject("unscoped_gap_search_anchor")
        if ctx.opportunity.project_ref and "project_ref" not in origins:
            return reject("missing_gap_search_project")
    rewritten = " ".join(term for term, _, _ in matched)
    if len(rewritten) > MAX_QUERY_CHARS:
        return reject("query_too_long")
    if not _safe(rewritten):
        return reject("sensitive_query")
    normalizations = []
    if any(repaired for _, _, repaired in matched):
        normalizations.append("cjk_phrase_spacing")
    if text != query or (rewritten != text and not normalizations):
        normalizations.append("text_normalized")
    return rewritten, QueryAudit(
        "agent_rewrite", "validated", tuple(sorted(origins)), digest, strong,
        tuple(normalizations), query_fingerprint(rewritten),
    )

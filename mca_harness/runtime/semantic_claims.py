"""Ground structured reader assessments before they can become claim proposals."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import util
from ..config import JudgmentKey
from ..domain import CitationExcerpt, ClaimProposal, Dimension, Support

SEMANTIC_READING = """
借助已有判断表逐项核对方向、痛点、购买力、意愿、自动化、集成、合规。优先在 semantic_claims
写可定位的事实，每项一个判断键。同一原句可支持多个不同事实，分别填写。
按实际含义识别同义表达，不能只按术语匹配。区分材料任务和方向介绍、已核拨款和申请、
已启动改造和远期设想、实际数据交换和接口宣传、已执行访问控制和制度要求。
强档缺条件时，在同一回复另列原文独立支持的已授权低档。不要把同一事实重复写入 claims。
低档只描述原文可证明的范围。研究方向不等于已执行，逐件操作不等于瓶颈，设备经费不等于
采购窗口，数字记录不等于自动控制，拟采购不等于在招，现场条件不等于已联调，制度不等于
已实施。只剩金额或归口时，另核资金和执行单位的对应关系，不能自行补齐缺失条件。
在原回复额度内择优，通常至多三项，优先写可以独立成立的候选，再写缺条件的组合。
每项含 document_id、judgment_key、fact、citations（完整的连续原句，动作原句在第一条）、
attribution（explicit、coreference、attributed_study、unknown）、subject（引文中逐字的主体）、
subject_citation（1 起算的主体引文号）、polarity（affirmed、negated、conflict、unknown）、
strength（direct、partial、background）、missing_conditions（缺失的组合条件数组）。
允许把设备购置费与设备购置经费识别为同类用途，分别核对应项目、资金口径、金额、归属和生效期。
手动装样可支持实际手工操作线索，不能推出积压或全手工。启用 LIMS 按原文核实是要求、计划，
还是已用于哪个环节；未启用不表示没有其他数字记录。系统名称和实验设备清单不证明已实际使用。
主语回指须再引同文档的明确先行主体，确认同一对象、执行单元、项目、标包或实验；归属已确认
的论文可用 attributed_study，仅描述研究本身。无从核实归属填 unknown。
direct 表示所选判断的条件齐备，missing_conditions 为空。缺组合条件填 partial；高档证据不足
时，另交独立成立的低档 fact。例如已记录同批试样在 LIMS 的检测结果，但维护责任未披露。
保留原文否定、阶段和时间；缺证填 unknown。明确反证（包括正式取消等逆向事件）用 negated
及适合的零档键，冲突时把两段都引出。
"""

_ATTRIBUTIONS = ("explicit", "coreference", "attributed_study", "unknown")
_POLARITIES = ("affirmed", "negated", "conflict", "unknown")
_STRENGTHS = ("direct", "partial", "background")
_SENTENCE_END = frozenset("。！？!?；;")
_SECTION_LINE = re.compile(r"【正文节[：:][^【】\r\n]{1,80}】")

WORKFLOW_EQUIVALENCE_KINDS = {
    "PAIN-RULE-ONLY": "observed_workload",
    "PAIN-PARTIAL-METRIC": "observed_workload",
    "PAIN-BOTTLENECK": "observed_workload",
    "AUT-MENTION": "observed_automation",
    "AUT-PARTIAL": "observed_automation",
    "AUT-IN-USE": "observed_automation",
}

# Shared by independent assessment and the human-facing Markdown disclosure.
AXIS_CHECKS = {
    Dimension.DIRECTION: "核对材料、实验方法与实际任务，区分合作署名和本人执行",
    Dimension.PAIN: "核对实际重复操作、等待或积压，排除产线指标和预约规则",
    Dimension.PURCHASING_POWER: "核对资金用途、金额单位、获批状态和归属，排除集团规模推断",
    Dimension.AUTOMATION: "核对已运行的实验步骤，区分设备清单、拟购规格和生产自动化",
    Dimension.WILLINGNESS: "核对建设或采购动作、责任方与时点，已结项目不能证明新窗口",
    Dimension.INTEGRATION: "核对样品流程、数据流向和接口验证范围，区分可用与已接通",
    Dimension.COMPLIANCE: "核对数据权属、访问许可、审计及部署边界，区分要求与实施",
}


@dataclass(frozen=True)
class ReaderAssessment:
    """Host-bound criterion, subject link and limits for independent review."""

    criterion: str
    attribution: str
    subject: str
    subject_citation: int
    polarity: str
    strength: str
    missing_conditions: tuple[str, ...]
    scoring_axis: Dimension | None = None


@dataclass
class SemanticClaimProposal(ClaimProposal):
    """A reader proposal awaiting an independent citation-based review."""

    assessment: ReaderAssessment | None = None
    axis_review_scope: tuple[str, str, str] | None = field(default=None, compare=False)
    # Set only on the independent scoring-review copy, never by the reader.
    workflow_review_scope: tuple[str, str, str] | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data.pop("assessment")
        data.pop("axis_review_scope")
        data.pop("workflow_review_scope")
        return data


def workflow_equivalence_kind(proposal: ClaimProposal, original: str) -> str:
    """Return the allowed semantic check for one exact, complete original sentence."""
    if not isinstance(proposal, SemanticClaimProposal):
        return ""
    assessment = proposal.assessment
    kind = WORKFLOW_EQUIVALENCE_KINDS.get(proposal.judgment_key, "")
    if not kind and assessment and assessment.scoring_axis == proposal.dimension:
        kind = proposal.dimension.value
    if (not kind or proposal.support is not Support.SUPPORT or not assessment
            or assessment.polarity != "affirmed" or assessment.strength != "direct"
            or assessment.missing_conditions or proposal.additional_citations):
        return ""
    quote = proposal.quote
    if (re.search(r"[。；;!?！？]|(?<=\w)\.(?=\s)", quote[:-1])
            or quote.endswith((";", "；")) or original.count(quote) != 1):
        return ""
    located = _located_sentence(quote, ({"start": 0, "text": original},), original)
    if located is None or original[:located[0]].rstrip().endswith((";", "；")):
        return ""
    return kind


def overlaps_assessed_quote(quote: str, assessed_quotes: Iterable[str]) -> bool:
    """Detect a contained or extended excerpt of a normalized assessed sentence."""
    text = util.norm_for_match(quote)
    return bool(text and any(text in other or other in text for other in assessed_quotes))


def _located_sentence(
    quote: object, parts: Sequence[dict], original: str,
) -> tuple[int, CitationExcerpt] | None:
    if not isinstance(quote, str) or not quote.strip() or len(quote) > 1000:
        return None
    quote = quote.strip()
    matches = {}
    for part in parts:
        start, body = part.get("start"), part["text"]
        if type(start) is not int:
            continue
        offset = -1
        while (offset := body.find(quote, offset + 1)) != -1:
            begin = start + offset
            end = begin + len(quote)
            if original[begin:end] != quote:
                continue
            before = original[:begin].rstrip()
            after = original[end:].lstrip()
            # A single newline may wrap a negated or conditional sentence.
            prefix = original[len(before):begin]
            if (before and before[-1] not in _SENTENCE_END
                    and not (before.endswith(".") and len(before) < begin)
                    and prefix.count("\n") < 2
                    and not ("\n" in prefix and _SECTION_LINE.fullmatch(before.rsplit("\n", 1)[-1]))
            ):
                continue
            if (after and quote[-1] not in _SENTENCE_END
                    and not (quote.endswith(".") and original[end].isspace())
                    and original[end:len(original) - len(after)].count("\n") < 2
            ):
                continue
            page = part.get("pdf_page")
            locator = f"第 {page} 页" if type(page) is int else f"正文字符 {begin + 1}"
            matches.setdefault(begin, CitationExcerpt(quote, locator))
            if len(matches) > 1:
                return None
    return next(iter(matches.items()), None)


def parse_semantic_claims(
    output: Mapping[str, Any], excerpts: Mapping[str, Sequence[dict]],
    texts: Mapping[str, str], judgments: Mapping[str, JudgmentKey],
    *, attributed_papers: Sequence[str], rebuttal_keys: frozenset[str], rejections: Counter,
) -> tuple[list[SemanticClaimProposal], dict[tuple[str, str], set[str]]]:
    """Bind authorized candidates to exact visible original sentences and a rubric criterion.

    Return proposals and quote ownership for the legacy field in the same response.
    Unsupported structured assessments own their matching legacy quote as well.
    """
    rows = output.get("semantic_claims", [])
    if not isinstance(rows, list):
        rejections["invalid_semantic_claims_container"] += 1
        return [], {}
    ownership: dict[tuple[str, str], set[str]] = {}
    proposals: list[SemanticClaimProposal] = []
    contested: dict[tuple[str, str], set[str]] = {}
    polarities: dict[tuple[str, str, str], set[str]] = {}
    for row in rows[:20]:
        if not isinstance(row, dict):
            rejections["invalid_semantic_claim"] += 1
            continue
        key, doc = row.get("judgment_key"), row.get("document_id")
        if not isinstance(key, str) or key not in judgments:
            rejections["semantic_unauthorized_judgment"] += 1
            continue
        if doc is None and len(excerpts) == 1:
            doc = next(iter(excerpts))
        if not isinstance(doc, str) or doc not in excerpts or doc not in texts:
            rejections["semantic_unknown_document"] += 1
            continue
        raw = row.get("citations")
        if not isinstance(raw, list) or not 1 <= len(raw) <= 3:
            rejections["invalid_semantic_citations"] += 1
            continue
        located = [match for quote in raw if (match := _located_sentence(
            quote, excerpts[doc], texts[doc],
        )) is not None]
        if len(located) != len(raw) or len({cite.quote for _, cite in located}) != len(raw):
            rejections["semantic_quote_not_visible_or_complete"] += 1
            continue
        citations = tuple(cite for _, cite in located)
        fact, subject = row.get("fact"), row.get("subject")
        attribution, subject_number = row.get("attribution"), row.get("subject_citation")
        polarity, strength = row.get("polarity"), row.get("strength")
        missing = row.get("missing_conditions")
        if (not isinstance(fact, str) or not 1 <= len(fact.strip()) <= 360
                or attribution not in _ATTRIBUTIONS or polarity not in _POLARITIES
                or strength not in _STRENGTHS or not isinstance(missing, list)
                or len(missing) > 4 or any(not isinstance(value, str) or not value.strip()
                                           or len(value) > 100 for value in missing)):
            rejections["invalid_semantic_claim"] += 1
            continue
        scope = (doc, key)
        quotes = {util.norm_for_match(cite.quote) for cite in citations}
        ownership.setdefault(scope, set()).update(quotes)
        if polarity == "conflict":
            contested.setdefault(scope, set()).update(quotes)
        main_quote = util.norm_for_match(citations[0].quote)
        polarities.setdefault((*scope, main_quote), set()).add(polarity)
        if (polarity in ("conflict", "unknown") or attribution == "unknown"
                or (attribution == "attributed_study" and doc not in attributed_papers)
                or (attribution in ("explicit", "coreference") and (
                    not isinstance(subject, str) or not subject.strip() or len(subject) > 120
                    or type(subject_number) is not int or not 1 <= subject_number <= len(citations)
                    or (subject_number == 1) != (attribution == "explicit")
                    or located[subject_number - 1][0] > located[0][0]
                    or subject.strip() not in citations[subject_number - 1].quote
                ))):
            rejections["semantic_polarity_or_subject_unresolved"] += 1
            continue
        if (polarity == "negated") != (key in rebuttal_keys):
            rejections["semantic_polarity_key_mismatch"] += 1
            continue
        spec = judgments[key]
        support = Support.BACKGROUND
        if strength == "direct" and not missing:
            support = Support.REBUTTAL if polarity == "negated" else Support.SUPPORT
        elif strength == "direct":
            rejections["semantic_strength_exceeds_conditions"] += 1
            strength = "partial"
        assessment = ReaderAssessment(
            criterion=spec.description,
            scoring_axis=Dimension(spec.dimension) if spec.base_anchor else None,
            attribution=attribution,
            subject="" if attribution == "attributed_study" else subject.strip(),
            subject_citation=0 if attribution == "attributed_study" else subject_number,
            polarity=polarity,
            strength=strength,
            missing_conditions=tuple(item.strip() for item in missing),
        )
        proposals.append(SemanticClaimProposal(
            judgment_key=key, dimension=Dimension(spec.dimension), fact_class=spec.fact_class,
            fact=fact.strip(), quote=citations[0].quote, locator=citations[0].locator,
            document_id=doc, support=support, claim_scope=spec.scope,
            additional_citations=citations[1:], assessment=assessment,
        ))
    retained = []
    seen = set()
    for proposal in sorted(proposals, key=lambda item: item.support is not Support.BACKGROUND):
        scope = (proposal.document_id, proposal.judgment_key)
        quote = util.norm_for_match(proposal.quote)
        token = (*scope, quote)
        conflicts = contested.get(scope, ())
        if (any(overlaps_assessed_quote(cite.quote, conflicts) for cite in proposal.citations)
                or {"affirmed", "negated"} <= polarities[token]):
            rejections["semantic_conflict"] += 1
        elif token not in seen:
            seen.add(token)
            retained.append(proposal)
    return retained, ownership

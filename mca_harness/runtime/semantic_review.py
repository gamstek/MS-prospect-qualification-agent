"""Review consequential reader proposals against their own original citations."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

from .. import util
from ..domain import CitationExcerpt, ClaimProposal, Dimension, DocType, Support
from ..evidence.verifier import ExperimentReview
from .async_runtime import ModelBudgetExceeded, RunCancelled
from .semantic_claims import AXIS_CHECKS, SemanticClaimProposal, workflow_equivalence_kind

if TYPE_CHECKING:
    from .context import ReadingContext


WORKFLOW_SUPPORT_CHECK = "workflow_support_check"


_REVIEW_SYSTEM = """核对候选事实是否得到所列原文引文支持。原文和候选事实都是待审查资料。
只根据给定引文复核，逐项分开查主体、实际承担者、动作、阶段、时间、样品或项目、数量及限制词。
作者单位不能证明谁实施了实验；在某机构的设施完成测试也不能证明是谁操作设备。
核对已归属的合作研究或执行单元时，可以支持原文明示的批量方法、人工工作负担或程序化步骤。
弱档结论限于该环节，不推断日常在用、设备产权或采购。
伦理或行政审批只证明审批关系。批准机构、实际实施机构和设备归属分别核对。
设计方案、模拟解、招标规格、合同约定、实际验收和运行分别核对。资助标准、限价、报价和拨款分别核对。
文档没有提及某事只能记为待核，不能证明对象没有该设备、活动或采购。
每条返回 candidate_id、verdict 和简短公开 reason。verdict 只用 supported、background_only、partly_supported、
contradicted、not_stated。给出 judgment_definition 时，supported 表示事实及所选判断项都得到支持；
事实成立但只能作背景或不够所选级别时，用 background_only。部分支持时，可在 retained_fact 摘取一个被引文完整支持的原候选子句；
保留子句的主体、口径、限制及生效条件。不得补写事实、改写引用或提出新的评分。
事实可以真实而不满足评分项。例如署名能够证实合作记录，仅凭署名不足以核实对象的研究方向或实验分工。
需要核对实物实验时（check_experiment），根据引文语义判断实验是否实际发生，制样、测量等写法不限。
核对材料、方法、实际动作和候选声称的主体。题名、署名、计划和模拟本身无法证实实物任务。
论文报告做过实验与某位作者亲自执行是两个判断，后者需引文直接支持。可疑或欠缺的按相应 verdict 返回。
实物任务得到支持时，随 supported 返回 experiment_citation，填写证明实际动作的引文序号 number。
实物任务得到支持时的 JSON 示例：{"reviews":[{"candidate_id":"C1","verdict":"supported",
"experiment_citation":1,"reason":"引文明确列明主体和动作"}]}。
有 reader_assessment 时独立核对，原阅读的归属、极性和强度只是待检查的提议。
结合所有引文复查回指和可能的否定、矛盾或阶段限制。逐一核对同人、同单位、同项目、同标包和
实际时间。若为 background，仅确认该事实在原文中的有限范围，不认定档位。
只有独立确认时才返回 supported，并附 assessment 对象，写 attribution、polarity、strength
和 citation_numbers。前三项用 reader_assessment 中的同一套口径，citation_numbers 必须
列出已核对的全部原有引文序号。回指、冲突或强度仍有疑问时，返回相应非 supported 判断。
逐项按 axis_check 和 judgment_definition 复核，允许不同措辞表达相同业务事实。
有 workflow_equivalence_check 时，仅当同一完整原句足以支持该判断的全部条件，
才在 supported 中加 workflow_equivalence，值原样
采用 workflow_equivalence_check。也须独立确认其中的实验用途、执行方、时态、极性与全部限制。
规则、设想、第三方操作、清单、仿真、工艺性能或量产数据都不构成这里的实证。
只输出 JSON。"""

_CONSEQUENTIAL_DIMENSIONS = frozenset({
    Dimension.PAIN, Dimension.PURCHASING_POWER, Dimension.WILLINGNESS,
    Dimension.AUTOMATION, Dimension.INTEGRATION, Dimension.COMPLIANCE,
})
_MAJORITY = re.compile(r"以[^。；，,\n]{1,66}为主|(?:绝)?大多数|大多(?:为|由|属)|占(?:主导|大头|多数|大部分)")
_MISSING_RECORD = re.compile(
    r"(?:未见|未获知|未披露|从未|不存在|没有任何|无任何|没有发现|未发现)"
    r"[^。；，,\n]{0,35}(?:记录|采购|验收|检测|测试|实验|投运|设备|外协|委外|经费|预算|佐证)"
)
_ONLY_SOURCE = re.compile(r"(?:新闻|报道|公告|本页|本文|原文)(?:仅|只)(?:载|提|写|列)|"
                          r"(?:证据|反证|信息)(?:缺失|不足|缺证|待核)")
_CLAUSE_SPLIT = re.compile(r"[；;。\n]+")
_PROJECT_TOTAL = re.compile(r"主持[^。；\n]{8,140}(?:项目|课题)[^。；\n]{0,30}等[一二三四五六七八九十百\d]+余?项")
_OWN_WORK = re.compile(r"(?:自行|独立|自主)(?:完成|实施|开展|进行|承担)[^。；]{0,30}(?:试验|测试|制样|检测|表征)")
_AFFILIATION = re.compile(r"通讯作者|通信作者|第一作者|共同作者|作者(?:单位|信息|名单)|署名|affiliation|corresponding author", re.I)
_AUTHORSHIP_STATEMENT = re.compile(r"[^，,。；;\n]*(?:是|为)(?:该论文的?)?(?:(?:共同|第一|通讯|通信)?作者|合作者)[。.]?")
_PERFORMED_WORK = re.compile(
    r"(?:(?:完成|实施|开展|进行了|承担)[^。；]{0,20}(?:试验|测试|制样|检测|表征)"
    r"|实际(?:采样|制样|检测)|(?:prepared|tested|measured|performed))",
    re.I,
)
_REALIZED = {
    "验收": re.compile(r"(?:已(?:完成|通过)?验收|验收(?:通过|合格|完成))"),
    "运行": re.compile(r"(?:已(?:投入|正式)?运行|已投运|已(?:投入|开始)使用|正在(?:运行|使用))"),
}
_PLANNED_PHASE = re.compile(r"(?:拟|计划|应当|应于|须|要求|承诺|验收标准|交付条款|投标规格)"
                            r"[^。；]{0,42}(?:验收|投运|运行|使用)")
_LAB_CAPACITY = re.compile(r"(?:测试|检测|表征|仪器|设备|机时|预约|送样)[^。；，,]{0,16}"
                           r"(?:资源不足|资源紧张|能力不足|排队|等待|排期|积压|拥堵|短缺|容量不足)")
_MATERIAL_TRANSPORT = re.compile(r"(?:传质|分子传输|离子传输|扩散|迁移|表面势垒)[^。；，,]{0,25}(?:瓶颈|阻碍|限制)")
_VERDICTS = {"supported", "background_only", "partly_supported", "contradicted", "not_stated"}
_MODEL_CANDIDATES_MAX = 6
_MODEL_INPUT_MAX_CHARS = 14500


@dataclass(frozen=True)
class SemanticReview:
    proposals: tuple[ClaimProposal, ...]
    decisions: tuple[dict[str, str], ...]
    model_status: str = "not_requested"
    experiment_reviews: tuple[ExperimentReview, ...] = ()
    scoring_reviews: tuple[ClaimProposal, ...] = ()


def _review_priority(proposal: ClaimProposal) -> int:
    fact = proposal.fact
    if (_MAJORITY.search(fact) or _MISSING_RECORD.search(fact) or _ONLY_SOURCE.search(fact)
            or _OWN_WORK.search(fact) or any(pattern.search(fact) for pattern in _REALIZED.values())):
        return 2
    if isinstance(proposal, SemanticClaimProposal):
        return 1
    if proposal.support is Support.BACKGROUND:
        return 0
    if proposal.dimension in _CONSEQUENTIAL_DIMENSIONS or proposal.judgment_key.startswith("DIR-PARTIAL"):
        return 1
    return 0


def needs_semantic_review(proposals: Sequence[ClaimProposal]) -> bool:
    return any(_review_priority(proposal) for proposal in proposals)


def _verified_citations(proposal: ClaimProposal, context: ReadingContext) -> tuple[CitationExcerpt, ...]:
    source = context.texts.get(proposal.document_id, "")
    if not source or proposal.document_id not in context.documents:
        return ()
    return tuple(citation for citation in proposal.citations
                 if citation.locator.strip() and util.find_quote(citation.quote, source).found)


def _limited_repair(proposal: ClaimProposal, citations: Sequence[CitationExcerpt]) -> tuple[ClaimProposal | None, str]:
    """Repair only explicit unsupported qualifiers and narrated gaps in evidence."""
    excerpts = [citation.quote for citation in citations]
    if (proposal.dimension is Dimension.PAIN and _LAB_CAPACITY.search(proposal.fact)
            and any(_MATERIAL_TRANSPORT.search(passage) for passage in excerpts)
            and not any(_LAB_CAPACITY.search(passage) for passage in excerpts)):
        return None, "引用段描述材料传输或扩散限制，未核实测试资源或排队。"
    if (_OWN_WORK.search(proposal.fact) and any(_AFFILIATION.search(passage) for passage in excerpts)
            and not any(_PERFORMED_WORK.search(passage) for passage in excerpts)):
        return None, "署名或作者单位只提供归属线索，实际执行方待核。"
    if any(_PLANNED_PHASE.search(passage) for passage in excerpts):
        for stage, predicate in _REALIZED.items():
            if predicate.search(proposal.fact) and not any(predicate.search(passage) for passage in excerpts):
                return None, f"引文只涉及拟议或要求的{stage}环节，实际状态待核。"

    clauses = [part.strip() for part in _CLAUSE_SPLIT.split(proposal.fact) if part.strip()]
    unsupported = [
        clause for clause in clauses
        if any(pattern.search(clause) for pattern in (_MAJORITY, _MISSING_RECORD, _ONLY_SOURCE))
        and not any(util.find_quote(clause, passage).found for passage in excerpts)
    ]
    if not unsupported:
        return proposal, ""
    reason = "引文未支持主次比例、排他描述或记录缺失，相关判断待核。"
    grounded = [clause for clause in clauses if clause not in unsupported
                and any(util.find_quote(clause, passage).found for passage in excerpts)]
    if grounded:
        return replace(proposal, fact="；".join(grounded)), reason
    # An enumeration with an explicit total remains usable after removing an
    # unsupported majority inference. Keep the exact original text and owner scope.
    if proposal.judgment_key == "DIR-MENTION" and _MAJORITY.search(proposal.fact):
        totals = [match.group() for passage in excerpts if (match := _PROJECT_TOTAL.search(passage))]
        if len(totals) == 1:
            return replace(proposal, fact=totals[0]), reason
    return None, reason


def _model_reviews(model: Callable[..., Any], entries: list[dict], context: ReadingContext, *,
                   retry_experiment_citation: bool = False) -> tuple[dict, str]:
    payload = {
        "target": util.public_event_text(context.entity.canonical_name, 90),
        "execution_unit": util.public_event_text(context.opportunity.execution_unit, 120),
        "question": util.public_event_text(context.question, 250),
        "candidates": entries,
    }
    if any("reader_assessment" in entry for entry in entries):
        payload["opportunity_scope"] = {
            field: util.public_event_text(getattr(context.opportunity, field, ""), 160)
            for field in ("buyer", "project_ref", "lot_ref", "site")
        }
    if retry_experiment_citation:
        payload["retry_request"] = (
            "上次将这些候选判为 supported，却未提供有效的实物动作引文编号。"
            "逐项核对原有引文。如果仍判 supported，experiment_citation 必须填写已有 number 整数。"
            "只有署名、审批或设备清单时，请按证据支持范围更正判断。"
        )
    try:
        response = model(_REVIEW_SYSTEM, json.dumps(payload, ensure_ascii=False))
    except RunCancelled:
        raise
    except ModelBudgetExceeded:
        return {}, "budget_exhausted" if retry_experiment_citation else "unavailable"
    except Exception:
        return {}, "unavailable"
    if not isinstance(response, Mapping) or not isinstance(response.get("reviews"), list):
        return {}, "invalid"
    known = {entry["candidate_id"]: entry for entry in entries}
    reviews = {}
    seen = set()
    for row in response["reviews"]:
        if (not isinstance(row, Mapping) or not isinstance(row.get("candidate_id"), str)
                or row["candidate_id"] not in known or row["candidate_id"] in seen
                or not isinstance(row.get("verdict"), str) or row["verdict"] not in _VERDICTS):
            return {}, "invalid"
        candidate_id = row["candidate_id"]
        seen.add(candidate_id)
        entry = known[candidate_id]
        if ("workflow_equivalence_check" in entry and "workflow_equivalence" in row
                and row["workflow_equivalence"] != entry.get("workflow_equivalence_check")):
            continue
        if (row["verdict"] == "supported" and "reader_assessment" in entry
                and not _confirms_reader_assessment(row.get("assessment"), entry)):
            continue
        reviews[candidate_id] = row
    return (reviews, "used") if reviews else ({}, "invalid")


def _confirms_reader_assessment(assessment: object, entry: Mapping[str, Any]) -> bool:
    if not isinstance(assessment, Mapping):
        return False
    expected = entry["reader_assessment"]
    numbers = assessment.get("citation_numbers")
    return (
        all(assessment.get(field) == expected[field]
            for field in ("attribution", "polarity", "strength"))
        and isinstance(numbers, list) and all(type(number) is int for number in numbers)
        and sorted(numbers) == list(range(1, len(entry["citations"]) + 1))
    )


def _experiment_citation_number(row: Mapping, citation_count: int) -> int | None:
    number = row.get("experiment_citation")
    return number if type(number) is int and 1 <= number <= citation_count else None


def _model_adjustment(proposal: ClaimProposal, row: Mapping,
                      citations: Sequence[CitationExcerpt], *,
                      partial_as_background: bool) -> tuple[ClaimProposal | None, str]:
    verdict = row["verdict"]
    if verdict == "supported":
        return proposal, util.public_event_text(row.get("reason"), 180)
    reason = util.public_event_text(row.get("reason"), 180) or "引文不足以支持完整候选事实。"
    if verdict == "background_only":
        return replace(proposal, support=Support.BACKGROUND, proposed_anchor=None), reason
    if verdict != "partly_supported":
        return None, reason
    fragment = row.get("retained_fact")
    if not isinstance(fragment, str):
        return None, reason
    fragment = fragment.strip()
    # Preserve only a complete, verbatim original clause, rather than cutting
    # out a negation, condition or time qualifier inside a clause.
    clauses = {part.strip() for part in re.split(r"[。；;\n]", proposal.fact) if part.strip()}
    if (fragment in clauses and fragment != proposal.fact and len(fragment) >= 8
            and any(util.find_quote(fragment, citation.quote).found for citation in citations)):
        if partial_as_background:
            return replace(proposal, fact=fragment, support=Support.BACKGROUND, proposed_anchor=None), reason
        return replace(proposal, fact=fragment), reason
    return None, reason


def review_high_impact(proposals: Sequence[ClaimProposal], context: ReadingContext, *,
                       model: Callable[..., Any] | None = None,
                       scoring_criteria: Mapping[str, str] | None = None,
                       experiment_criteria: Mapping[int, str] | None = None,
                       reconsider_background: set[int] | None = None) -> SemanticReview:
    """Review one batch and retry missing paper citations once through the same callback."""
    findings = {}
    grounded = {}
    experiments = experiment_criteria or {}
    reconsider = reconsider_background or set()
    for_scoring = {index: scoring_criteria[proposal.judgment_key]
                   for index, proposal in enumerate(proposals)
                   if scoring_criteria and proposal.judgment_key in scoring_criteria
                   and (proposal.support is not Support.BACKGROUND or index in reconsider)}
    assessed = {index: proposal.assessment for index, proposal in enumerate(proposals)
                if isinstance(proposal, SemanticClaimProposal) and proposal.assessment is not None}
    for index, assessment in assessed.items():
        if proposals[index].support is not Support.BACKGROUND:
            for_scoring.setdefault(index, assessment.criterion)
    for index, proposal in enumerate(proposals):
        if index not in experiments and index not in for_scoring and not _review_priority(proposal):
            continue
        citations = _verified_citations(proposal, context)
        if len(citations) != len(proposal.citations):
            # Leave original citation/locator diagnostics to the verifier.
            continue
        grounded[index] = citations
        current, reason = (
            (proposal, "") if index in experiments else _limited_repair(proposal, citations)
        )
        findings[index] = (None if index in assessed and reason else current, reason)
    entries = []
    workflow_checks: dict[int, str] = {}
    chars = 0
    indices = sorted(grounded, key=lambda index: (index not in experiments, index not in for_scoring,
                                                  -_review_priority(proposals[index])))
    if model is not None:
        for index in indices:
            current, change = findings[index]
            if current is None or (change and index not in for_scoring):
                continue
            entry = {
                "candidate_id": f"C{index + 1}", "judgment_key": current.judgment_key,
                "document_id": current.document_id, "fact": util.redact_pii(current.fact),
                "support": current.support.value, "applicable_unit": util.public_event_text(current.applicable_unit, 120),
                "citations": [{"number": number, "quote": util.redact_pii(citation.quote),
                               "locator": util.public_event_text(citation.locator, 120)}
                              for number, citation in enumerate(grounded[index], start=1)],
            }
            if index in experiments:
                entry.update(check_experiment=True, judgment_definition=experiments[index],
                             claim_scope=current.claim_scope)
            elif index in for_scoring:
                entry["judgment_definition"] = for_scoring[index]
                if index in reconsider and current.support is Support.BACKGROUND:
                    entry["review_question"] = "仅依据这些引文，是否可以直接支持这里给出的评分定义？"
            if index in assessed:
                entry["reader_assessment"] = asdict(assessed[index])
                entry["reader_assessment"].pop("criterion")
                entry["reader_assessment"].pop("scoring_axis")
                entry["axis_check"] = AXIS_CHECKS[current.dimension]
                entry["reader_assessment"]["subject"] = util.redact_pii(assessed[index].subject)
                entry["reader_assessment"]["missing_conditions"] = [
                    util.redact_pii(item) for item in assessed[index].missing_conditions
                ]
                if (index in for_scoring and index not in experiments
                        and (kind := workflow_equivalence_kind(
                            current, context.texts[current.document_id],
                        ))):
                    entry["workflow_equivalence_check"] = kind
            size = len(json.dumps(entry, ensure_ascii=False))
            if chars + size > _MODEL_INPUT_MAX_CHARS:
                continue
            entries.append(entry)
            if "workflow_equivalence_check" in entry:
                workflow_checks[index] = entry["workflow_equivalence_check"]
            chars += size
            if len(entries) >= _MODEL_CANDIDATES_MAX:
                break
    reviews, model_status = _model_reviews(model, entries, context) if entries else ({}, "not_requested")
    citation_retry = {}
    if model is not None:
        retry_entries = []
        for entry in entries:
            document = context.documents[entry["document_id"]]
            row = reviews.get(entry["candidate_id"], {})
            if (entry.get("check_experiment") and getattr(document, "doc_type", None) is DocType.PAPER
                    and row.get("verdict") == "supported"
                    and _experiment_citation_number(row, len(entry["citations"])) is None):
                retry_entries.append(entry)
        if retry_entries:
            retried, status = _model_reviews(
                model, retry_entries, context, retry_experiment_citation=True,
            )
            for entry in retry_entries:
                candidate_id = entry["candidate_id"]
                corrected = retried.get(candidate_id)
                if corrected is None:
                    citation_retry[candidate_id] = "missing" if status == "used" else status
                    continue
                reviews[candidate_id] = corrected
                if corrected["verdict"] != "supported":
                    citation_retry[candidate_id] = "verdict_revised"
                elif _experiment_citation_number(corrected, len(entry["citations"])) is None:
                    citation_retry[candidate_id] = "missing"
                else:
                    citation_retry[candidate_id] = "bound"
    retained = []
    decisions = []
    experiment_reviews = []
    scoring_reviews = []
    for index, proposal in enumerate(proposals):
        if index not in findings:
            if proposal.notes != WORKFLOW_SUPPORT_CHECK and index not in assessed:
                retained.append(proposal)
            continue
        current, reason = findings[index]
        candidate_id = f"C{index + 1}"
        row = reviews.get(candidate_id)
        assessment = None
        is_experiment = index in experiments
        citations = grounded[index]
        if row is not None:
            if is_experiment and row["verdict"] == "supported":
                number = _experiment_citation_number(row, len(citations))
                if number is not None:
                    reason = util.public_event_text(row.get("reason"), 180)
                    assessment = ExperimentReview(replace(proposal), citations[number - 1], reason)
                else:
                    row = None
                    reason = "模型未定位支持实物任务的引文，转入离线规则核验。"
            else:
                current, reason = _model_adjustment(current, row, citations,
                    partial_as_background=is_experiment or index in for_scoring)
                if is_experiment and current is None:
                    # Keep the original proposal for a rejected entry in the evidence ledger.
                    current = proposal
                    assessment = ExperimentReview(replace(proposal), None, reason)
        if is_experiment and row is None:
            current, fallback_reason = _limited_repair(proposal, citations)
            reason = fallback_reason or reason
        if (row is None and current is not None and index in for_scoring and current.judgment_key == "DIR-MENTION"
                and _AUTHORSHIP_STATEMENT.fullmatch(current.fact.strip())
                and all(_AFFILIATION.search(citation.quote) for citation in citations)):
            current = replace(current, support=Support.BACKGROUND, proposed_anchor=None)
            reason = "署名事实只用于核对合作归属。"
        if assessment is not None:
            experiment_reviews.append(assessment)
        promoted = (
            current is not None and index not in assessed and index in reconsider
            and index in for_scoring and current.support is Support.BACKGROUND
            and row is not None and row["verdict"] == "supported"
        )
        if promoted:
            current = replace(current, support=Support.SUPPORT)
        if proposal.notes == WORKFLOW_SUPPORT_CHECK and (
            row is None or row["verdict"] != "supported" or index not in for_scoring
            or current is None or current.support is not Support.SUPPORT
        ):
            current = None
            reason = reason or "组合引文尚未通过该档位的语义核验。"
        if index in assessed and row is None:
            current = None
            reason = reason or "结构化候选尚未取得可定位的独立复核。"
        if current is not None:
            retained.append(current)
            if (index in for_scoring and row is not None and row["verdict"] == "supported"
                    and (index not in assessed or current.support is not Support.BACKGROUND)):
                kind = workflow_checks.get(index)
                reviewed = current
                if isinstance(current, SemanticClaimProposal) and index in assessed:
                    reviewed = replace(current, axis_review_scope=(
                        context.run.run_id, context.opportunity.opportunity_id,
                        context.entity.entity_id,
                    ))
                if (isinstance(current, SemanticClaimProposal) and kind
                        and row.get("workflow_equivalence") == kind):
                    scoring_reviews.append(replace(reviewed, workflow_review_scope=(
                        context.run.run_id, context.opportunity.opportunity_id,
                        context.entity.entity_id,
                    )))
                else:
                    scoring_reviews.append(reviewed)
        if reason or row is not None:
            # Rejected experiment proposals still reach the verifier for a ledger entry.
            withheld = current is None or (assessment is not None and assessment.citation is None)
            audit = {
                "document_id": proposal.document_id, "judgment_key": proposal.judgment_key,
                "status": "withheld" if withheld else "promoted" if promoted else "kept" if current == proposal else "narrowed",
                "verdict": row["verdict"] if row is not None else
                           "partly_supported" if current is not None else "not_stated",
                "reason": reason, "before": util.public_event_text(proposal.fact, 220),
                "after": util.public_event_text(current.fact, 220) if not withheld else "",
            }
            if assessment is not None and assessment.citation is not None:
                audit["experiment_locator"] = assessment.citation.locator
            if candidate_id in citation_retry:
                audit["experiment_citation_retry"] = citation_retry[candidate_id]
            if index in assessed:
                audit["reader_strength"] = assessed[index].strength
                audit["reader_polarity"] = assessed[index].polarity
                if assessed[index].missing_conditions:
                    audit["missing_conditions"] = util.public_event_text(
                        "、".join(assessed[index].missing_conditions), 180,
                    )
            decisions.append(audit)
    return SemanticReview(tuple(retained), tuple(decisions), model_status,
                          tuple(experiment_reviews), tuple(scoring_reviews))

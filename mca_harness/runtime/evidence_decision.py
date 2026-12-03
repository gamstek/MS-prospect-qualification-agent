"""Choose among evidence follow-ups already admitted by the host."""

from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from math import ceil
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from .. import util
from ..domain import (AccessLevel, Claim, ClaimStatus, DocumentVersion, Entity, Gap, Opportunity, Support,
                      opportunity_unit_matches)
from ..evidence.gap import BUSINESS_GAP_CODES, G_WINDOW_UNKNOWN
from .async_runtime import ModelBudgetExceeded, RunCancelled

if TYPE_CHECKING:
    from .evidence_history import EvidenceRouteHistory

_ROUTE_PRIOR_TRIALS = 2


@dataclass(frozen=True)
class EvidenceOption:
    option_id: str
    card_id: str
    kind: str
    question: str
    evidence_ids: tuple[str, ...] = ()
    detail: str = ""
    estimated_requests: int = 2
    target_dimensions: tuple[str, ...] = ()
    route: tuple[str, str, tuple[str, ...], str] | None = None
    history: EvidenceRouteHistory | None = None

    def new_weight(self, missing_weights: Mapping[str, int]) -> int:
        return sum(missing_weights.get(dim, 0) for dim in set(self.target_dimensions))

    def expected_weight(self, missing_weights: Mapping[str, int]) -> Fraction:
        if not self.history or not self.history.attempts:
            return Fraction(self.new_weight(missing_weights))
        total = sum(missing_weights.get(dim, 0) * (_ROUTE_PRIOR_TRIALS + self.history.dimension_hits.get(dim, 0))
                    for dim in set(self.target_dimensions))
        return Fraction(total, _ROUTE_PRIOR_TRIALS + self.history.attempts)

    def request_cost(self) -> int:
        if not self.history or not self.history.attempts:
            return self.estimated_requests
        empirical = Fraction(_ROUTE_PRIOR_TRIALS * self.estimated_requests + self.history.requests,
                             _ROUTE_PRIOR_TRIALS + self.history.attempts)
        # Historical efficiency must not shrink the known cost of a planned search and read.
        return max(self.estimated_requests, ceil(empirical))

    def estimate(self, missing_weights: Mapping[str, int]) -> dict[str, Any]:
        weight = self.expected_weight(missing_weights)
        estimate = {"estimated_new_weight": int(weight) if weight.denominator == 1 else round(float(weight), 2),
                    "estimated_requests": self.request_cost()}
        if self.history:
            estimate.update(historical_attempts=self.history.attempts, historical_readbacks=self.history.readbacks,
                            historical_requests=self.history.requests)
        return estimate


@dataclass(frozen=True)
class EvidenceDecision:
    option_ids: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    reason: str
    expected_change: str
    stop_if: str
    method: str
    comparison: Mapping[str, Any] | None = None


def comparison_evidence(options: Sequence[EvidenceOption], claims: Sequence[Claim],
                        documents: Mapping[str, DocumentVersion], opportunity: Opportunity,
                        cutoff: str) -> dict[str, list[dict]]:
    """Offer grounded evidence for the decision, with original families kept separate."""
    usable = []
    copied_families = {}
    unit_keys = {util.norm_for_match(unit) for unit in (opportunity.execution_unit, opportunity.buyer,
                                                         *opportunity.unit_aliases) if unit}
    for claim in claims:
        doc = documents.get(claim.document_id)
        if (doc is None or doc.run_id != opportunity.run_id or claim.run_id != opportunity.run_id
                or doc.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                or (doc.publish_date and cutoff and doc.publish_date > cutoff)
                or claim.status is not ClaimStatus.ACCEPTED
                or claim.support not in (Support.SUPPORT, Support.REBUTTAL)
                or claim.opportunity_id != opportunity.opportunity_id or claim.claim_scope == "group"
                or util.norm_for_match(claim.applicable_unit or "") not in unit_keys):
            continue
        doi = str((doc.identifiers or {}).get("doi") or "").lower()
        family = f"doi:{doi}" if doi else doc.source_family or util.domain_of(doc.url)
        if family:
            if doc.content_fingerprint:
                family = copied_families.setdefault(doc.content_fingerprint, family)
            usable.append((claim, doc, family))
    result = {}
    for option in options:
        refs = set(option.evidence_ids)
        candidates = [row for row in usable if row[0].dimension.value in option.target_dimensions
                      or row[0].claim_id in refs or row[0].document_id in refs]
        candidates.sort(key=lambda row: (row[0].dimension.value in option.target_dimensions,
                                        row[0].claim_id in refs or row[0].document_id in refs,
                                        row[0].validated_anchor or 0, row[1].publish_date or ""), reverse=True)
        families = set()
        for claim, doc, family in candidates:
            if family in families:
                continue
            families.add(family)
            result.setdefault(option.option_id, []).append({
                "claim_id": claim.claim_id, "document_id": doc.document_id, "source_family": family,
                "dimension": claim.dimension.value, "fact_class": claim.fact_class, "support": claim.support.value,
                "unit": util.public_event_text(claim.applicable_unit, 80), "published": doc.publish_date or "",
                "fact": util.public_event_text(claim.fact, 150), "quote": util.public_event_text(claim.quote, 150),
            })
            if len(families) == 3:
                break
    return result


_GAP_LABELS = {
    "G_ACADEMIC_ASSOCIATION": "学者、执行单元与材料任务的关联",
    "G_INDUSTRY_ASSOCIATION": "企业、基地与工序的关联",
    "G_ACADEMIC_INTENT": "课题组的建设或改造意愿",
    "G_INDUSTRY_INTENT": "项目建设或采购意愿",
    "G_ACADEMIC_NEED": "课题组的实际需求",
    "G_INDUSTRY_NEED": "工序的实际需求",
    "G_ACADEMIC_NEED_PREVIEW": "课题组既有测试流程和设备的预研",
    "G_INDUSTRY_NEED_PREVIEW": "现场工序和设备的预研",
    "G_QUALIFICATION_PENDING": "对象身份与归属",
    "G_WINDOW_UNKNOWN": "采购窗口状态",
}
_ASSOCIATION_KINDS = {
    "field_trial", "author_identity", "participant_role", "paper_methods", "test_report", "test_method",
}
_INTERNAL_KINDS = {
    "shared_instrument", "instrument_name", "instrument_model", "testing_lab", "lab_operations",
    "operating_record", "calibration", "interface",
}
_EXTERNAL_KINDS = {
    "external_testing", "outsourced_testing", "test_contract", "test_service", "service_record",
    "handoff", "data_handoff",
}
_PROCUREMENT_KINDS = {"institution_procurement", "procurement_window", "project_procurement", "procurement_original"}
_INTENT_KINDS = _PROCUREMENT_KINDS | {"official_project", "project_number"}
_NEED_KINDS = _INTERNAL_KINDS | _EXTERNAL_KINDS | {
    "grant_equipment_budget", "grant_shared_instrument", "paper_instrument_topic",
}
_NEED_SUFFIXES = ("_NEED", "_NEED_PREVIEW")
_MAX_MODEL_OPTIONS = 12
_ROLE_CLAUSE = re.compile(r"[。！？；;\r\n]+")
_ROLE_UNCERTAIN = re.compile(r"拟|计划|将委托|尚未|未进行|未完成|(?:尚|仍)需|模拟(?:试验|测试)|"
                             r"\b(?:planned|will be|would be|not|simulation)\b", re.IGNORECASE)
_MATERIAL_TEST = (r"(?:测试|检测|表征|检验|(?:抗压|拉拔|加载|疲劳|力学性能|材料性能|样品|试样)试验)"
                  r"(?!方案|计划|设备|制度|指南|标准|记录|培训|采购)")
_ACTUAL_MEASURE = r"(?:已?完成(?:了)?|已?实施了?|进行了|开展了|实测了?|操作[^，,]{0,20}完成)"
_OPERATOR_GROUP = r"(?:课题组|团队|试验组|检测组|实验室|研究组|中心)?"


def infer_performing_role(
    claims: Sequence[Claim], *, opportunity: Opportunity, entity: Entity,
    texts: Mapping[str, str],
) -> str:
    """Infer who performed measurements from literal, scoped, accepted claims."""
    names = tuple(dict.fromkeys(name for name in (entity.canonical_name, *entity.aliases,
                                                 opportunity.execution_unit) if name and len(name) >= 2))
    if not names or opportunity.entity_id != entity.entity_id:
        return "unknown"
    target = "|".join((re.escape(name) if util.has_cjk(name)
                       else rf"(?<!\w){re.escape(name)}(?!\w)") for name in names)
    subject = rf"(?:{target})\s*{_OPERATOR_GROUP}\s*"
    provider = r"[^，,:：]{0,55}?(?:第三方|外部机构|实验室|检测中心|检测机构|检测公司|研究院|研究所|大学|有限公司)"
    internal = re.compile(
        rf"{subject}(?:本次|自行|自主|在本单位)?(?:(?:使用|利用|采用)[^，,]{{1,26}}?)?"
        rf"{_ACTUAL_MEASURE}[^，,]{{0,24}}?{_MATERIAL_TEST}"
        rf"|{subject}(?:performed|completed|conducted)\b[^,]{{0,60}}?\b(?:test(?:s|ing)?|measurements?|characterization)\b",
        re.IGNORECASE,
    )
    external = re.compile(
        rf"{subject}(?:将[^，,]{{1,22}}?)?(?:委托|交由|送(?:样)?至)\s*{provider}\s*"
        rf"{_ACTUAL_MEASURE}[^，,]{{0,24}}?{_MATERIAL_TEST}"
        rf"|{subject}(?:的)?(?:样品|试样|材料)[^，,]{{0,18}}?由\s*{provider}\s*"
        rf"{_ACTUAL_MEASURE}[^，,]{{0,24}}?{_MATERIAL_TEST}"
        rf"|(?:specimens|samples) from (?:{target})\s+were (?:tested|measured) by (?:an? )?"
        r"(?:external|third-party|independent)\b",
        re.IGNORECASE,
    )
    roles = set()
    for claim in claims:
        if (claim.status is not ClaimStatus.ACCEPTED or claim.support is not Support.SUPPORT
                or claim.run_id != opportunity.run_id or claim.opportunity_id != opportunity.opportunity_id
                or claim.entity_id != entity.entity_id or claim.claim_scope == "group"
                or not opportunity_unit_matches(opportunity, claim.applicable_unit)):
            continue
        original = texts.get(claim.document_id, "")
        for citation in claim.citations:
            if not util.find_quote(citation.quote, original).found:
                continue
            for clause in _ROLE_CLAUSE.split(util.nfkc(citation.quote)):
                if _ROLE_UNCERTAIN.search(clause):
                    continue
                if external.search(clause):
                    roles.add("external")
                if internal.search(clause):
                    roles.add("internal")
    return next(iter(roles)) if len(roles) == 1 else "unknown"


def _priority(option: EvidenceOption, gap_code: str, role: str) -> int:
    if gap_code.endswith("_ASSOCIATION") or gap_code == "G_QUALIFICATION_PENDING":
        if option.kind in _ASSOCIATION_KINDS:
            return 0
        return 2 if option.kind in _PROCUREMENT_KINDS else 1
    if gap_code.endswith(_NEED_SUFFIXES):
        if role == "external":
            if option.kind in _EXTERNAL_KINDS:
                return 0
            return 2 if option.kind in _INTERNAL_KINDS | _PROCUREMENT_KINDS else 1
        if role == "internal" and option.kind in _INTERNAL_KINDS:
            return 0
        return 2 if option.kind in _PROCUREMENT_KINDS else 1
    if gap_code.endswith("_INTENT") or gap_code == "G_WINDOW_UNKNOWN":
        if option.kind in {"procurement_window", "project_procurement", "procurement_original"}:
            return 0
        if option.kind in _INTENT_KINDS:
            return 1
        return 2
    return 1


def business_gaps_by_option(options: Sequence[EvidenceOption], gaps: Sequence[Gap]) -> dict[str, str]:
    """Associate a supported search with its own active judgment or preview."""
    actionable = [gap for gap in gaps if gap.reason_code in BUSINESS_GAP_CODES]
    matched = {}
    for option in options:
        if option.kind == "research_grant_original":
            continue  # Research funding affects purchasing power, independently of construction intent.
        if option.kind in {"project_procurement", "procurement_original", "institution_procurement"} and any(
                gap.reason_code == G_WINDOW_UNKNOWN for gap in gaps):
            matched[option.option_id] = G_WINDOW_UNKNOWN
            continue
        preferred = ()
        if option.kind in _ASSOCIATION_KINDS:
            preferred = ("_ASSOCIATION",)
        elif option.kind in _INTENT_KINDS:
            preferred = ("_INTENT",)
        elif option.kind in _NEED_KINDS:
            preferred = _NEED_SUFFIXES
        topic = next((gap for gap in actionable if preferred and gap.reason_code.endswith(preferred)), None)
        by_card = next((gap for gap in actionable if option.card_id in gap.suggested_cards), None)
        by_dimension = next((gap for gap in actionable if gap.dimension and gap.dimension.value in option.target_dimensions), None)
        if gap := topic or by_card or by_dimension:
            matched[option.option_id] = gap.reason_code
    return matched


def choose_evidence_next(
    options: Sequence[EvidenceOption], *, gap_code: str = "", role: str = "",
    requests_remaining: int, max_choices: int = 2,
    missing_weights: Mapping[str, int] | None = None,
    option_gap_codes: Mapping[str, str] | None = None,
    model: Callable[[dict[str, Any]], Any] | None = None,
    compared_evidence: Mapping[str, Sequence[Mapping[str, str]]] | None = None,
) -> EvidenceDecision:
    """Select up to two options given an independently verified testing role."""
    capacity = max(0, min(max_choices, 2))
    usable: dict[str, EvidenceOption] = {}
    for option in options:
        if option.option_id and option.estimated_requests >= 0 and option.request_cost() <= requests_remaining:
            usable.setdefault(option.option_id, option)
    weights = dict(missing_weights or {})

    def rank(option: EvidenceOption, remaining: Mapping[str, int]) -> tuple:
        efficiency = -option.expected_weight(remaining) / max(1, option.request_cost())
        if option_gap_codes is None:
            return _priority(option, gap_code, role), efficiency
        code = option_gap_codes.get(option.option_id, "")
        local_priority = _priority(option, code, role)
        role_mismatch = bool(code.endswith(_NEED_SUFFIXES) and role in {"internal", "external"} and local_priority == 2)
        return role_mismatch, efficiency, not code, code.endswith("_PREVIEW"), local_priority

    ranked = sorted(usable.values(), key=lambda option: rank(option, weights))
    if not capacity or not ranked:
        return EvidenceDecision((), (), "当前没有预算内可执行的补证任务。", "",
                                "记录未核事项，等待可用原件或后续批次。", "rule")

    if model is not None and len(ranked) > 1:
        offered = ranked[:_MAX_MODEL_OPTIONS]
        payload = {
            "pending_decision": ("并行核验可推进的判断" if option_gap_codes is not None else _GAP_LABELS.get(gap_code, gap_code)),
            "performing_role": role,
            "requests_remaining": requests_remaining,
            "max_choices": capacity,
            "options": [
                {"option_id": option.option_id, "card_id": option.card_id, "kind": option.kind,
                 "question": util.public_event_text(option.question, limit=220),
                 "detail": util.public_event_text(option.detail, limit=250),
                 "evidence_ids": list(option.evidence_ids),
                 **option.estimate(weights)}
                for option in offered
            ],
            "instructions": (
                "只在列出的可执行选项里选下一步，优先处理当前缺口和单位请求的预计新增证据权重。"
                "返回 option_ids、evidence_ids、reason、expected_change、stop_if。"
                "引用依据须来自入选项。预期变化写成有条件的结果，不能宣称已经核实。"
                "同一原件相关选项可以比较，不得扩展到任意工具或网址。"
            ),
        }
        if option_gap_codes is not None:
            for row in payload["options"]:
                code = option_gap_codes.get(row["option_id"], "")
                row["pending_decision"] = _GAP_LABELS.get(code, code)
        if compared_evidence:
            for row in payload["options"]:
                if originals := compared_evidence.get(row["option_id"]):
                    row["verified_originals"] = list(originals)
            payload["instructions"] += (
                "有多份已核原件时，可给 comparison。字段为 option_id、compared_with、claim_ids、"
                "hypotheses（两个待验证的解释）、discriminator（须回读的原件及字段）、if_present、if_conflicting。"
                "用已核原件的 claim_id 说明验证依据。改变默认顺序时须有两份独立原件。"
                "if_present 和 if_conflicting 写实际核对两种结果时如何更新判断。"
                "空结果或访问失败只保留待核。")
        try:
            response = model(payload)
        except (ModelBudgetExceeded, RunCancelled):
            raise
        except Exception:
            response = None
        shown = {option.option_id: option for option in offered}
        best_ratio = min(rank(option, weights)[1] for option in offered)
        highest_priority = rank(ranked[0], weights)[0] if option_gap_codes is None else None
        if (decision := _model_decision(response, shown, capacity, requests_remaining,
                                        gap_code, role, highest_priority,
                                        rank if option_gap_codes is not None or best_ratio < 0 else None,
                                        weights, option_gap_codes, compared_evidence or {})) is not None:
            return decision

    selected: list[EvidenceOption] = []
    requests_left = requests_remaining
    while ranked and len(selected) < capacity:
        affordable = [option for option in ranked if option.request_cost() <= requests_left]
        if not affordable:
            break
        option = min(affordable, key=lambda option: rank(option, weights))
        ranked.remove(option)
        selected.append(option)
        requests_left -= option.request_cost()
        for dim in option.target_dimensions:
            weights.pop(dim, None)
    chosen_gap = gap_code if option_gap_codes is None else option_gap_codes.get(selected[0].option_id, "")
    decision = _rule_decision(selected, chosen_gap, role)
    estimate = selected[0].estimate(missing_weights or {})
    if expected := estimate["estimated_new_weight"]:
        return EvidenceDecision(decision.option_ids, decision.evidence_ids,
            f"{decision.reason} 此项预计新增权重 {expected}，需 {estimate['estimated_requests']} 次请求。",
            decision.expected_change, decision.stop_if, decision.method)
    return decision


def _validated_comparison(raw: Any, selected: EvidenceOption, usable: Mapping[str, EvidenceOption],
                          evidence: Mapping[str, Sequence[Mapping[str, str]]]) -> dict | None:
    if not isinstance(raw, Mapping) or raw.get("option_id") != selected.option_id:
        return None
    other_id = raw.get("compared_with")
    if not isinstance(other_id, str) or other_id == selected.option_id or other_id not in usable:
        return None
    records = {row["claim_id"]: row for option_id in (other_id, selected.option_id)
               for row in evidence.get(option_id, ())}
    ids = raw.get("claim_ids")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 3
            or any(not isinstance(ref, str) or ref not in records for ref in ids)
            or not any(row["claim_id"] in ids and (not selected.target_dimensions or
                       row.get("dimension") in selected.target_dimensions) for row in evidence.get(selected.option_id, ()))):
        return None
    explanations = raw.get("hypotheses")
    fields = ("discriminator", "if_present", "if_conflicting")
    if (not isinstance(explanations, list) or len(explanations) != 2
            or any(not isinstance(text, str) for text in (*explanations, *(raw.get(key) for key in fields)))):
        return None
    hypotheses = [util.public_event_text(text, 155) for text in explanations]
    texts = {key: util.public_event_text(raw[key], 180) for key in fields}
    if (not all((*hypotheses, *texts.values()))
            or util.norm_for_match(hypotheses[0]) == util.norm_for_match(hypotheses[1])
            or util.norm_for_match(texts["if_present"]) == util.norm_for_match(texts["if_conflicting"])):
        return None
    return {"option_id": selected.option_id, "compared_with": other_id, "claim_ids": list(dict.fromkeys(ids)),
            "independent_originals": len({records[ref]["source_family"] for ref in ids}),
            "hypotheses": hypotheses, **texts}


def _model_decision(
    response: Any, usable: Mapping[str, EvidenceOption], capacity: int, requests: int,
    gap_code: str, role: str, highest_priority: int | None,
    rank: Callable[[EvidenceOption, Mapping[str, int]], tuple] | None,
    weights: Mapping[str, int],
    option_gap_codes: Mapping[str, str] | None,
    compared_evidence: Mapping[str, Sequence[Mapping[str, str]]],
) -> EvidenceDecision | None:
    if not isinstance(response, Mapping):
        return None
    ids = response.get("option_ids")
    if (not isinstance(ids, (list, tuple)) or not 1 <= len(ids) <= capacity
            or any(not isinstance(option_id, str) or option_id not in usable for option_id in ids)
            or len(set(ids)) != len(ids)):
        return None
    selected = [usable[option_id] for option_id in ids]
    first_priority = _priority(selected[0], gap_code, role)
    if (sum(option.request_cost() for option in selected) > requests
            or (highest_priority == 0 and first_priority != 0)
            or (highest_priority == 1 and first_priority == 2)):
        return None
    comparison = _validated_comparison(response.get("comparison"), selected[0], usable, compared_evidence)
    if rank:
        available = list(usable.values())
        remaining = dict(weights)
        for option in selected:
            best = min((candidate for candidate in available if candidate.request_cost() <= requests),
                       key=lambda candidate: rank(candidate, remaining))
            if rank(option, remaining) > rank(best, remaining):
                codes = option_gap_codes or {}
                current_gap = codes.get(option.option_id, gap_code)
                best_gap = codes.get(best.option_id, gap_code)
                same_question = current_gap == best_gap and (
                    bool(current_gap) or bool(set(option.target_dimensions) & set(best.target_dimensions)))
                if (option is not selected[0] or not comparison or comparison["independent_originals"] < 2
                        or comparison["compared_with"] != best.option_id
                        or not same_question or _priority(option, current_gap, role) > _priority(best, best_gap, role)):
                    return None
            available.remove(option)
            requests -= option.request_cost()
            for dim in option.target_dimensions:
                remaining.pop(dim, None)
    chosen_gap = gap_code if option_gap_codes is None else option_gap_codes.get(selected[0].option_id, "")
    default = _rule_decision(selected, chosen_gap, role)
    evidence_ids = response.get("evidence_ids", default.evidence_ids)
    if (not isinstance(evidence_ids, (list, tuple))
            or any(not isinstance(ref, str) or ref not in default.evidence_ids for ref in evidence_ids)):
        return None
    summaries = []
    for key in ("reason", "expected_change", "stop_if"):
        value = response.get(key)
        if value is not None and not isinstance(value, str):
            return None
        summaries.append(util.public_event_text(value, limit=220) or getattr(default, key))
    return EvidenceDecision(tuple(ids), tuple(dict.fromkeys(evidence_ids or default.evidence_ids)),
                            *summaries, "model", comparison)


def _rule_decision(
    selected: Sequence[EvidenceOption], gap_code: str, role: str,
) -> EvidenceDecision:
    ids = tuple(option.option_id for option in selected)
    refs = tuple(dict.fromkeys(ref for option in selected for ref in option.evidence_ids))
    gap = _GAP_LABELS.get(gap_code)
    reason = f"先处理{gap}，沿已读原件的标识补证。" if gap else "沿已读原件的标识补证。"
    if gap_code.endswith(_NEED_SUFFIXES) and role == "external" and selected[0].kind in _EXTERNAL_KINDS:
        reason = "已核实有外部测试方，优先追服务记录和样品、数据交接。"
    elif gap_code.endswith(_NEED_SUFFIXES) and role == "internal" and selected[0].kind in _INTERNAL_KINDS:
        reason = "已核实执行单元内部承担测试，优先追实际仪器和运行环节。"
    questions = "；".join(dict.fromkeys(option.question for option in selected if option.question))
    expected_change = util.public_event_text(questions, limit=220)
    return EvidenceDecision(ids, refs, reason, expected_change,
                            "核实目标事实后结束此项。原件缺失、异号或归属待核时保留缺口。", "rule")

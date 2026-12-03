"""Deterministic Chinese Markdown reports built from the frozen ledger view.

Implements ``docs/CONTRACTS.md`` §6.2 / technical-design §8.3 (“报告器的字段来源”).
The renderer is a pure function of the frozen view handed in by the runner: it
never reads the clock, the network or the ledger and it *never* prints model
reasoning.  Every score / conclusion line carries ``claim_id`` and
``document_id`` so it can be traced back to a document version; inferences are
labelled “假设/待核”.

Eight sections come from ``config/report_map.v1.json``; when a section has no
underlying data the configured “无／不适用” marker plus a reason is printed.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..decision.device import mapping_from_claim
from ..decision.pilot import (
    BOTTLENECK_FACTS as _BOTTLENECK_FACTS,
    INTERFACE_LAYERS as _INTERFACE_LAYERS,
    MATERIAL_TASK_FACTS as _MATERIAL_TASK_FACTS,
    build_pilot_plan as _pilot_plan,
    matching_claims as _matching_claims,
    score_dimensions as _score_dimensions,
)
from ..decision.tiers import representative_scores
from ..decision.workflow import parallel_workflow_enabled, workflow_enabled
from ..domain import (
    DIMENSIONS,
    Claim,
    ClaimStatus,
    Confidence,
    Conflict,
    Dimension,
    DocumentVersion,
    Entity,
    Gap,
    Opportunity,
    OpportunityScore,
    PilotPlan as _PilotPlan,
    QueryTask,
    Stage,
    Support,
    Tier,
    ToolObservation,
    Track,
    reason_label,
)
from ..errors import ConfigError, ContractError
from .publish import evidence_date_is_traceable

__all__ = ["render_track_report", "render_summary", "traceability_check"]

_SPACES_RE = re.compile(r"[ \t\u3000]+")

_TIER_ORDER: dict[str, int] = {"priority": 0, "verify": 1, "excluded": 2}
_TRACK_TITLES: dict[str, str] = {"academic": "学术客户", "industry": "产业客户"}

_FIELD_LABELS: dict[str, str] = {
    # §1 intake
    "run_id": "批次 run_id",
    "cutoff_date": "研究截止日",
    "cutoff_tz": "截止时区",
    "tracks": "路径（tracks）",
    "material_scope": "材料范围",
    "roster_version": "名单版本",
    "config_digest": "规则摘要",
    "device_table_version": "设备表版本",
    "raw_rows": "原始行数",
    "valid_entities": "有效对象",
    "duplicate_rows": "重复合并",
    "clarify_rows": "待澄清",
    "unsupported_rows": "暂不支持",
    "not_sampled_rows": "未抽中（未评估）",
    "opportunity_splits": "机会拆分",
    "sampling_note": "抽样说明",
    # §2 profile
    "entity_id": "对象 ID",
    "canonical_name": "规范名",
    "track": "路径",
    "execution_unit": "执行单元",
    "experiment_stage": "实验环节",
    "identity_status": "身份状态",
    "hard_gate_result": "准入门槛",
    "exclusion_reasons": "排除原因",
    "clarify_items": "澄清项",
    # §2 procurement decision roles (V2 §2)
    "stage": "阶段",
    "site": "场址",
    "buyer": "采购主体",
    "project_ref": "项目/标包",
    "usage_department": "使用部门",
    "instrument_manager": "仪器管理方",
    "budget_owner": "预算/采购归口",
    "security_reviewer": "信息与安全评审方",
    # §3 research
    "card_id": "卡号",
    "target_gap": "目标缺口",
    "tool": "工具",
    "sources": "来源",
    "observation_status": "观察状态",
    "document_id": "文档版本",
    "publisher": "发布者",
    "publish_date": "发布日",
    "access_level": "读取层级",
    "locator": "页面/段落",
    "quote": "原文摘记",
    "judgment_key": "判断键",
    "status": "状态",
    "reason_code": "理由码",
    "confidence": "置信",
    "source_family": "来源家族",
    "url": "原始链接",
    "doc_type": "文档类型",
    "event_date": "事件日",
    "fiscal_year": "财年",
    "fetched_at": "抓取日",
    "source_type": "来源类型",
    "source_name": "来源名称",
    # §4 scoring
    "dimension": "维度",
    "anchor": "锚点",
    "weight": "权重",
    "contribution": "加权贡献",
    "claim_ids": "证据 ID",
    "fact_classes": "事实类别",
    "dimension_confidence": "维度置信",
    "total_s": "总分 S",
    "lower_l": "下限 L",
    "upper_u": "上限 U",
    "coverage": "覆盖率",
    "opportunity_confidence": "机会置信",
    "device_table_gate": "设备表门",
    # §5 tiers
    "tier": "档位",
    "rank": "名次",
    "entity": "对象",
    "total_or_range": "总分/区间",
    "window_status": "窗口",
    "qualification": "资格",
    "risk": "风险",
    "ordering_keys": "排序键",
    "representative": "代表机会",
    # §6 matching
    "pain_fact": "痛点事实",
    "bottleneck": "瓶颈判断",
    "phase1_hypothesis": "一阶段配置假设",
    "weakest_link": "最弱环节",
    "device_rows": "设备表行",
    "device_mapping": "设备映射",
    "interface_checks": "接口核查",
    "interface_layers": "接口四层核对",
    "demand_card": "需求卡",
    "open_checks": "待查项",
    "owner": "责任角色",
    # §7 risk
    "conflict_id": "冲突 ID",
    "opposing_claims": "对立证据",
    "resolution": "处理",
    "risk_code": "风险码",
    "ban": "禁项",
    "pii_check": "PII 检查",
    "data_boundary": "数据边界",
    "reviewer": "复核人",
    "review_due": "复核日",
    # §8 next
    "priority": "优先序",
    "missing_dimension": "缺失维度",
    "suggested_cards": "建议卡号",
    "next_question": "下一问题",
    "owner_role": "责任角色",
    "review_date": "复核日",
    "stop_reason": "停止原因",
    "role_handoff": "触达前准备与角色交付物",
    "pilot_card": "试点卡",
    "metrics": "本批可自动计算的验收指标",
}


#: V2 §2 procurement decision roles: (report label, opportunity attribute).
_ROLE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("阶段", "stage"),
    ("场址", "site"),
    ("采购主体", "buyer"),
    ("项目/标包", "project_ref"),
    ("使用部门", "usage_department"),
    ("仪器管理方", "instrument_manager"),
    ("预算/采购归口", "budget_owner"),
    ("信息与安全评审方", "security_reviewer"),
)

#: device-mapping gap codes -> readable Chinese (V2 §6 / device.py).
_DEVICE_GAP_CN: dict[str, str] = {
    "device_table": "公司设备表版本",
    "device_table_version": "设备表版本一致性",
    "row_no": "设备表行号",
    "both_interfaces": "双方接口",
    "documented_basis": "文档依据",
    "joint_validation_record": "联合验证记录",
}

_WEAK_LINK_CN: dict[str, str] = dict(_DEVICE_GAP_CN)
_WEAK_LINK_CN.update({"": "待核"})

#: V2 §8 role handoff: (role key in report_map.role_handoff, display label).
_HANDOFF_ROLES: tuple[tuple[str, str], ...] = (
    ("researcher", "研究员（researcher）"),
    ("bd", "BD"),
    ("presales", "售前（应用工程师）"),
    ("pilot", "试点（客户与售前双方）"),
)

#: fallback handoff deliverables when the config map is missing (older frozen maps).
_HANDOFF_DEFAULTS: dict[str, tuple[str, ...]] = {
    "researcher": ("一页证据卡", "事实/推断分开", "官方业务入口", "反证"),
    "bd": ("确认的基线", "职责与可讨论范围", "触达前准备"),
    "presales": ("接口清单", "权限或设备表缺口", "数据流与安全界限"),
    "pilot": ("独立样品数", "中位与 P90 周转", "人工分钟", "返测率",
              "样品 ID 与结果关联成功率"),
}

_HANDOFF_STATUS: dict[str, str] = {
    "researcher": "待核：补证队列完成后交付一页证据卡，事实与推断分列",
    "bd": "待核：确认基线与职责/可讨论范围后再经授权触达",
    "presales": "待核：接口清单、权限或设备表缺口、数据流与安全界限",
    "pilot": "待采集：双方确认样本量、质量基线、验收与停止条件后再扩展",
}

#: V2 §8.2 pilot baseline: (display name, collection rule).  No value is invented.
_PILOT_BASELINE: tuple[tuple[str, str], ...] = (
    ("独立样品数", "同方法、同样品类型、同批量的独立样品数（不是读数次数）"),
    ("中位周转", "制备完成 → 合格报告可用的中位时长"),
    ("P90 周转", "同一口径的 P90 时长"),
    ("每批人工分钟", "制样、交接、测量、解析/签核的每批人工分钟"),
    ("返测率", "返测批数 ÷ 测试批数"),
    ("样品 ID-结果关联成功率", "样品 ID 与结果一一对应、可抽核的成功率"),
)

_PILOT_PENDING = "待采集（假设/待核）"

#: V2 §8.3 acceptance metrics that cannot be computed from the frozen view.
_UNCOMPUTABLE_METRICS: tuple[tuple[str, str], ...] = (
    ("原机会误判开放率", "需真实批次的已核标包标签；冻结视图不足以自动计算"),
    ("主体误归率", "需人工裁决标签后才可计算"),
    ("Precision@K", "需人工确认值得触达的正例；无优先对象记不适用，不估作 100%"),
    ("查漏与效率", "需人工预标正例集与新增独立证据数"),
)


# --------------------------------------------------------------------------- #
# view normalisation (accept mappings or sequences; deterministic ordering)
# --------------------------------------------------------------------------- #
def _as_items(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value[key] for key in sorted(value, key=str)]
    if isinstance(value, (str, bytes)):
        return []
    return list(value)


def _claim_map(claims: Any) -> dict[str, Claim]:
    out: dict[str, Claim] = {}
    for item in _as_items(claims):
        claim_id = getattr(item, "claim_id", "") or ""
        if claim_id:
            out[str(claim_id)] = item
    return out


def _doc_map(documents: Any) -> dict[str, DocumentVersion]:
    out: dict[str, DocumentVersion] = {}
    for item in _as_items(documents):
        document_id = getattr(item, "document_id", "") or ""
        if document_id:
            out[str(document_id)] = item
    return out


def _score_map(scores: Any) -> dict[str, OpportunityScore]:
    out: dict[str, OpportunityScore] = {}
    if isinstance(scores, Mapping):
        for key in sorted(scores, key=str):
            score = scores[key]
            opp_id = getattr(score, "opportunity_id", "") or str(key)
            out[str(opp_id)] = score
    else:
        for item in _as_items(scores):
            opp_id = getattr(item, "opportunity_id", "") or ""
            if opp_id:
                out[str(opp_id)] = item
    return out


def _entity_map(entities: Any) -> dict[str, Entity]:
    return {str(e.entity_id): e for e in _as_items(entities) if getattr(e, "entity_id", "")}


def _track_value(value: Any) -> str:
    if isinstance(value, Track):
        return value.value
    text = getattr(value, "value", None)
    return str(text if text is not None else value)


def _enum_cn(value: Any, default: str = "—") -> str:
    if value is None:
        return default
    prop = getattr(value, "value_cn", None)
    if prop is not None:
        return str(prop)
    return str(value)


def _document_access_label(document: DocumentVersion, *, localized: bool = True) -> str:
    access_level = getattr(document, "access_level", None)
    label = "—"
    if access_level:
        label = _enum_cn(access_level) if localized else _track_value(access_level)
    if (getattr(document, "identifiers", {}) or {}).get("html_body_fallback") == "full_page":
        return f"{label}（整页文本回退）"
    return label


def _fmt_num(value: Any, default: str = "—") -> str:
    if value is None or value == "":
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{number:.2f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _plain_text(value: Any, *, limit: int | None = 400) -> str:
    """Single-line display text: keeps Chinese punctuation, collapses blanks."""
    if value is None:
        return "—"
    raw = str(value).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in raw.split("\n") if line.strip()]
    text = "；".join(lines)
    text = _SPACES_RE.sub(" ", text).strip()
    if limit is not None and len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or "—"


def _md(value: Any, *, limit: int | None = 220) -> str:
    """Escape a string for a Markdown table cell (deterministic, single line)."""
    return _plain_text(value, limit=limit).replace("|", "\\|")


def _md_plain(value: Any, *, limit: int = 400) -> str:
    return _plain_text(value, limit=limit)


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]], *,
           unabridged_columns: Sequence[int] = ()) -> list[str]:
    header = "| " + " | ".join(str(h) for h in headers) + " |"
    divider = "| " + " | ".join("---" for _ in headers) + " |"
    lines = [header, divider]
    for row in rows:
        cells = [_md(cell, limit=None if index in unabridged_columns else 220)
                 for index, cell in enumerate(row)]
        # pad / trim so the markdown table stays well-formed
        if len(cells) < len(headers):
            cells.extend("—" for _ in range(len(headers) - len(cells)))
        lines.append("| " + " | ".join(cells[: len(headers)]) + " |")
    return lines


# --------------------------------------------------------------------------- #
# config access
# --------------------------------------------------------------------------- #
def _report_map(config: Any) -> Mapping[str, Any]:
    mapping = getattr(config, "report_map", None)
    if not isinstance(mapping, Mapping):
        raise ConfigError("config.report_map 缺失或类型不正确")
    if not mapping.get("sections"):
        raise ConfigError("config.report_map 缺少 sections")
    return mapping


def _sections(config: Any) -> list[Mapping[str, Any]]:
    sections = list(_report_map(config).get("sections") or [])
    if len(sections) != 8:
        raise ConfigError(f"report_map.sections 必须为 8 节，当前 {len(sections)} 节")
    for index, section in enumerate(sections, start=1):
        if int(section.get("no", 0)) != index:
            raise ConfigError(f"report_map.sections 第 {index} 节编号不连续")
        if not section.get("title"):
            raise ConfigError(f"report_map.sections 第 {index} 节缺少标题")
    return sections


def _section(config: Any, section_id: str) -> Mapping[str, Any]:
    for section in _sections(config):
        if section.get("id") == section_id:
            return section
    raise ConfigError(f"report_map 缺少小节 {section_id}")


def _empty_marker(config: Any, section_id: str) -> str:
    reason = _section(config, section_id).get("empty") or ""
    marker = _threshold(config, "report.empty_marker", "无／不适用")
    if reason:
        if not reason.startswith(str(marker)):
            return f"{marker}：{reason}"
        return str(reason)
    return f"{marker}：本节无可用冻结数据。"


def _sub_empty(config: Any, section_id: str, reason: str) -> str:
    """Compact “无／不适用（原因）” marker for sub-parts of a section."""
    marker = _threshold(config, "report.empty_marker", "无／不适用")
    section_reason = str(_section(config, section_id).get("empty") or "")
    if "：" in section_reason:
        section_reason = section_reason.split("：", 1)[1]
    text = reason or section_reason or "本节无可用冻结数据"
    return f"{marker}（{text}）"


def _threshold(config: Any, path: str, default: Any) -> Any:
    thresholds = getattr(config, "thresholds", None)
    getter = getattr(thresholds, "get", None)
    if not callable(getter):
        return default
    try:
        value = getter(path, default)
    except Exception:  # pragma: no cover - defensive only
        return default
    return default if value is None else value


def _policy(config: Any, path: str, default: Any = None) -> Any:
    policy = getattr(config, "policy", None)
    getter = getattr(policy, "get", None)
    if callable(getter):
        return getter(path, default)
    return default


def _playbook(config: Any, track: str) -> Any:
    playbooks = getattr(config, "playbooks", None)
    if isinstance(playbooks, Mapping):
        return playbooks.get(track)
    return None


def _rubric(config: Any) -> Any:
    return getattr(config, "rubric", None)


def _dimension_label(config: Any, dimension: str) -> str:
    rubric = _rubric(config)
    dimensions = getattr(rubric, "dimensions", None)
    if isinstance(dimensions, Mapping):
        entry = dimensions.get(dimension)
        if isinstance(entry, Mapping) and entry.get("label_cn"):
            return str(entry["label_cn"])
    try:
        return Dimension(dimension).value_cn
    except ValueError:  # pragma: no cover - dimension list is closed
        return dimension


def _weights(config: Any, track: str) -> dict[str, int]:
    rubric = _rubric(config)
    weights = getattr(rubric, "weights", None)
    if not isinstance(weights, Mapping):
        return {}
    table = weights.get(track) or weights.get(Track(track)) or {}
    out: dict[str, int] = {}
    for key, value in dict(table).items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):  # pragma: no cover - validated config
            continue
    return out


def _track_title(config: Any, track: str) -> str:
    tracks = _report_map(config).get("tracks") or {}
    entry = tracks.get(track) if isinstance(tracks, Mapping) else None
    title = entry.get("title") if isinstance(entry, Mapping) else None
    return str(title or _TRACK_TITLES.get(track, track))


# --------------------------------------------------------------------------- #
# traceability
# --------------------------------------------------------------------------- #
def _norm_quote(text: str) -> str:
    return util.norm_for_match(text or "")


def _status_value(claim: Claim) -> str:
    return _track_value(getattr(claim, "status", "")) if getattr(claim, "status", None) is not None else ""


def traceability_check(*, scores: Any, claims: Any, documents: Any,
                       config: Any) -> list[str]:
    """Return a deterministic list of traceability problems (empty == pass).

    A score may only carry an anchor when it binds accepted claims of the same
    opportunity/dimension, and those claims must point at a stored document
    version whose quote is locatable and whose publication date is known.
    """
    problems: list[str] = []
    score_map = _score_map(scores)
    claim_map = _claim_map(claims)
    doc_map = _doc_map(documents)
    min_quote = int(_threshold(config, "report.min_quote_chars", 8))
    priority_min = float(_threshold(config, "tiers.priority_min", 70))
    parallel_workflow = parallel_workflow_enabled(config)

    for opp_id in sorted(score_map):
        score = score_map[opp_id]
        prefix = f"机会 {opp_id}"
        if not getattr(score, "opportunity_id", ""):
            problems.append(f"{prefix}: 评分缺少 opportunity_id")
        elif str(score.opportunity_id) != opp_id:
            problems.append(f"{prefix}: 评分 opportunity_id（{score.opportunity_id}）与键不一致")

        workflow = getattr(score, "business_workflow", None)
        if workflow is not None:
            intent_has_scope = workflow.association.status == "passed"
            if parallel_workflow and workflow.scope_bound is not None:
                intent_has_scope = (workflow.scope_bound is True
                                    and workflow.association.status in {"pending", "passed"}
                                    and bool(workflow.intent.claim_ids))
            if ((workflow.intent.status == "passed" and not intent_has_scope)
                    or (workflow.need.status in {"pending", "passed"} and workflow.intent.status != "passed")
                    or (workflow.need.status == "passed") != (workflow.pilot is not None)):
                problems.append(f"{prefix}: 三步判断的状态与证据交接不一致")
            for step in (workflow.association, workflow.intent, workflow.need):
                for claim_id in step.claim_ids:
                    claim = claim_map.get(claim_id)
                    if claim is None or claim.opportunity_id != opp_id or claim.document_id not in doc_map:
                        problems.append(f"{prefix}: 三步判断引用的证据 {claim_id} 无法回链到本机会原件")
                    elif step.status == "passed" and _status_value(claim) != ClaimStatus.ACCEPTED.value:
                        problems.append(f"{prefix}: 三步判断引用了未接纳的证据 {claim_id}")

        dimension_scores: dict[str, Any] = {}
        for key, dim_score in dict(getattr(score, "dimensions", {}) or {}).items():
            dimension = getattr(dim_score, "dimension", None)
            name = _track_value(dimension) if dimension is not None else str(key)
            dimension_scores[str(name)] = dim_score

        track_value = _track_value(getattr(score, "track", None))
        weights = _weights(config, track_value)
        formal = getattr(score, "s", None) is not None
        complete = bool(getattr(score, "complete", False))

        for dimension in DIMENSIONS:
            dim_score = dimension_scores.get(dimension.value)
            if dim_score is None:
                if formal or complete:
                    problems.append(
                        f"{prefix}: 缺少维度 {dimension.value}（{dimension.value_cn}），不得给出正式总分")
                continue
            anchor = getattr(dim_score, "anchor", None)
            claim_ids = [str(cid) for cid in (getattr(dim_score, "claim_ids", ()) or ())]
            if anchor is None:
                if formal or complete:
                    problems.append(f"{prefix}: 维度 {dimension.value} 锚点为空但评分标记为完整")
                continue
            try:
                anchor_int = int(anchor)
            except (TypeError, ValueError):
                problems.append(f"{prefix}: 维度 {dimension.value} 锚点不是整数：{anchor!r}")
                continue
            if not 0 <= anchor_int <= 5:
                problems.append(f"{prefix}: 维度 {dimension.value} 锚点越界：{anchor_int}")
            if not claim_ids:
                problems.append(
                    f"{prefix}: 维度 {dimension.value} 锚点 {anchor_int} 未绑定任何 claim_id")
                continue
            for claim_id in claim_ids:
                claim = claim_map.get(claim_id)
                if claim is None:
                    problems.append(f"{prefix}: 维度 {dimension.value} 引用的证据 {claim_id} 不在冻结证据集")
                    continue
                if _status_value(claim) != ClaimStatus.ACCEPTED.value:
                    problems.append(
                        f"{prefix}: 维度 {dimension.value} 引用的证据 {claim_id} 状态为"
                        f" {_enum_cn(getattr(claim, 'status', None))}，不能作为评分依据")
                claim_dimension = _track_value(getattr(claim, "dimension", None))
                if claim_dimension != dimension.value:
                    problems.append(
                        f"{prefix}: 证据 {claim_id} 维度为 {claim_dimension}，与评分维度 {dimension.value} 不一致")
                claim_opp = str(getattr(claim, "opportunity_id", "") or "")
                if claim_opp and claim_opp != opp_id:
                    problems.append(f"{prefix}: 证据 {claim_id} 属于机会 {claim_opp}，不是本机会")
                document_id = str(getattr(claim, "document_id", "") or "")
                if not document_id:
                    problems.append(f"{prefix}: 证据 {claim_id} 缺少 document_id")
                    continue
                document = doc_map.get(document_id)
                if document is None:
                    problems.append(f"{prefix}: 证据 {claim_id} 的文档版本 {document_id} 不在冻结文档集")
                    continue
                quote = str(getattr(claim, "quote", "") or "")
                if len(_norm_quote(quote)) < min_quote:
                    problems.append(
                        f"{prefix}: 证据 {claim_id} 原文摘记过短（<{min_quote} 字），无法定位")
                if not getattr(document, "publish_date", None):
                    problems.append(f"{prefix}: 文档版本 {document_id} 缺少公开日，无法核验时间窗")
                access = _track_value(getattr(document, "access_level", ""))
                if access in ("metadata", "index"):
                    problems.append(
                        f"{prefix}: 文档版本 {document_id} 读取层级为 {access}，不能支持带原文的分数")

        if formal:
            if not complete:
                problems.append(f"{prefix}: 存在正式总分但 complete=False")
            coverage = getattr(score, "coverage", None)
            if coverage is None or abs(float(coverage) - 1.0) > 1e-6:
                problems.append(f"{prefix}: 正式总分要求覆盖率=1.0，当前 {coverage!r}")
            if not getattr(score, "evidence_digest", ""):
                problems.append(f"{prefix}: 正式总分缺少 evidence_digest")
            if weights:
                expected = 0.0
                computable = True
                for dimension in DIMENSIONS:
                    dim_score = dimension_scores.get(dimension.value)
                    if dim_score is None or getattr(dim_score, "anchor", None) is None:
                        computable = False
                        break
                    expected += weights.get(dimension.value, 0) * int(dim_score.anchor) / 5
                if computable and abs(expected - float(score.s)) > 0.1:
                    problems.append(
                        f"{prefix}: 总分 {_fmt_num(score.s)} 与 rubric 权重复算 {expected:.2f} 不一致")
        rank = getattr(score, "rank", None)
        tier = getattr(score, "tier", None)
        if rank is not None and getattr(score, "s", None) is None:
            problems.append(f"{prefix}: 无正式总分却赋了名次（rank={rank}）")
        if tier is not None and _track_value(tier) == Tier.PRIORITY.value and getattr(score, "tier", None) is not None:
            if getattr(score, "s", None) is not None and float(score.s) < priority_min:
                problems.append(
                    f"{prefix}: 分档为优先名单但总分 {_fmt_num(score.s)} < 阈值 {priority_min:g}")
    return problems


# --------------------------------------------------------------------------- #
# shared rendering helpers
# --------------------------------------------------------------------------- #
def _claim_ref(claim: Claim | None, claim_id: str) -> str:
    document_id = str(getattr(claim, "document_id", "") or "") if claim is not None else ""
    return f"{claim_id}（{document_id}）" if document_id else claim_id


def _claim_binding_text(claim_ids: Sequence[str] | None,
                        claim_map: Mapping[str, Claim]) -> str:
    ids = [str(cid) for cid in (claim_ids or ())]
    if not ids:
        return "—"
    return "、".join(_claim_ref(claim_map.get(cid), cid) for cid in ids)


_REVENUE_AMOUNT_KEYS = ("cny_100m", "revenue_cny_100m", "revenue", "amount", "value")
_REVENUE_SCOPE_CN = {"group": "集团合并口径", "entity": "单体口径",
                     "group_or_entity": "集团或单体口径"}
_CLOSED_WINDOW_VALUES = {"awarded", "terminated", "accepted", "operational"}

#: internal risk codes -> (human readable explanation, 待核风险/硬阻断)
_RISK_LABELS: dict[str, tuple[str, str]] = {
    "COMPLIANCE_LOW": ("合规与数据安全证据偏低：权限、留存与部署边界尚不可审查", "待核风险"),
    "COMPLIANCE_GAP": ("合规与数据安全维度缺证", "待核风险"),
    "CONFIDENCE_LOW": ("证据置信度偏低：关键判断需更多独立来源交叉核验", "待核风险"),
    "DIMENSION_MISSING": ("存在缺维：未形成正式总分，按 V2 §4 保留区间", "待核风险"),
    "INCOMPLETE_SCORE": ("评分不完整：存在缺维或低置信维度", "待核风险"),
    "QUALIFICATION_PENDING": ("资格未决：营收、身份或项目经费待核", "待核风险"),
    "QUALIFICATION_FAIL": ("资格不符：未满足资格门槛", "硬阻断"),
    "WINDOW_UNKNOWN": ("任务或采购窗口状态未核", "待核风险"),
    "WINDOW_CLOSED": ("该机会窗口已关闭，只终结本机会", "硬阻断"),
    "CONFLICT_OPEN": ("存在未解决冲突，相关维度不可评", "待核风险"),
    "DEVICE_TABLE_MISSING": ("缺公司设备表版本：集成 4/5 分门槛不成立", "待核风险"),
    "REVIEW_REQUIRED": ("需人工复核：归属或口径无法自动判断", "待核风险"),
}
_HARD_RISK_CODE_HINTS = ("BLOCKED", "EXCLUDED", "BANNED", "FORBIDDEN", "NO_FUND",
                         "CANCELLED", "CLOSED", "REBUTTAL")
_HARD_RISK_TEXT_HINTS = ("禁联", "硬排除", "硬阻断", "已中标", "已终止", "已验收",
                         "已投运", "窗口已关闭")


def _expand_fields(mapping: Mapping[str, Any]) -> str:
    """Expand a mapping into ``字段=值`` pairs so a raw dict is never printed."""
    parts: list[str] = []
    for key in sorted(mapping, key=str):
        value = mapping[key]
        if isinstance(value, Mapping):
            text = _expand_fields(value)
        elif isinstance(value, (list, tuple, set)):
            text = "、".join(_human_text(item) for item in value)
        else:
            text = "待核" if value is None else _plain_text(value, limit=120)
        parts.append(f"{key}={text or '待核'}")
    return "；".join(parts)


def _human_text(value: Any, *, limit: int = 240) -> str:
    if value is None:
        return "待核"
    if isinstance(value, Mapping):
        return _expand_fields(value) or "待核"
    if isinstance(value, (list, tuple, set)):
        return "、".join(_human_text(item, limit=limit) for item in value) or "待核"
    return _plain_text(value, limit=limit)


def _looks_numeric(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    try:
        float(str(value).strip().replace(",", ""))
        return True
    except (TypeError, ValueError):
        return False


def _revenue_text(qualification: Mapping[str, Any]) -> str | None:
    """Human readable revenue for the qualification column (None = no revenue info)."""
    if "revenue" not in qualification:
        return None
    revenue = qualification.get("revenue")
    currency = qualification.get("currency") or qualification.get("revenue_currency") or ""
    fiscal_year = qualification.get("fiscal_year") or ""
    scope = qualification.get("scope") or qualification.get("revenue_scope") or ""
    amount: float | None = None
    if isinstance(revenue, Mapping):
        for key in _REVENUE_AMOUNT_KEYS:
            if _looks_numeric(revenue.get(key)):
                amount = float(str(revenue.get(key)).replace(",", ""))
                break
        currency = revenue.get("currency") or revenue.get("revenue_currency") or currency
        fiscal_year = revenue.get("fiscal_year") or fiscal_year
        scope = revenue.get("scope") or revenue.get("revenue_scope") or scope
    elif _looks_numeric(revenue):
        amount = float(str(revenue).replace(",", ""))
    if amount is None:
        return "营收未披露（待核）"
    scope_cn = _REVENUE_SCOPE_CN.get(str(scope), "")
    main = f"{scope_cn} {_fmt_num(amount)} 亿元".strip()
    meta: list[str] = []
    if scope and not scope_cn:
        meta.append(f"口径 {scope}（待核）")
    if currency:
        meta.append(str(currency))
    if fiscal_year:
        meta.append(f"财年 {fiscal_year}")
    if not meta:
        return main
    return f"{main}（{'，'.join(meta)}）"


def _qualification_text(score: OpportunityScore | None) -> str:
    """Human readable qualification: expands nested dicts, never prints raw braces."""
    if score is None:
        return "未评估"
    qualification = dict(getattr(score, "qualification", {}) or {})
    status = str(qualification.get("status", "") or "").lower()
    label = {"pass": "通过", "fail": "不通过", "pending": "待核"}.get(status, status or "未评估")
    details: list[str] = []
    reason_details: list[str] = []
    revenue_text = _revenue_text(qualification)
    if revenue_text:
        details.append(revenue_text)
    for item in qualification.get("reasons") or ():
        if item in (None, "", {}, []):
            continue
        reason_details.append(_human_text(item))
    details.extend(reason_details)
    if "revenue" in qualification and not details:
        details.append("营收未披露（待核）")
    if not details:
        return label
    if revenue_text and not reason_details:
        return f"{label}：{revenue_text}"
    return f"{label}（{'；'.join(util.distinct_ordered(details))}）"


def _risk_code(value: Any) -> str:
    """Return the internal risk code when the value carries one (else "")."""
    if isinstance(value, Mapping):
        return str(value.get("code") or value.get("risk_code") or value.get("key") or "").strip()
    text = _plain_text(value, limit=80)
    return "" if re.search(r"[\u4e00-\u9fff]", text) else text


def _hard_exclusion_codes(config: Any) -> set[str]:
    codes = _threshold(config, "risk.compliance_rebuttal_codes", ()) or ()
    return {str(code) for code in codes if code}


def _is_hard_risk(code: str, text: str, config: Any = None) -> bool:
    code_value = str(code or "")
    if code_value and code_value in _hard_exclusion_codes(config):
        return True
    if any(hint in code_value.upper() for hint in _HARD_RISK_CODE_HINTS):
        return True
    return any(word in (text or "") for word in _HARD_RISK_TEXT_HINTS)


def _risk_text(value: Any, config: Any = None) -> str:
    """Map an internal risk item to a readable Chinese sentence (never raw dict/code)."""
    code = _risk_code(value)
    if isinstance(value, Mapping):
        detail = ""
        for key in ("description", "message", "detail", "note"):
            if value.get(key):
                detail = _plain_text(value[key], limit=200)
                break
        rest = {key: val for key, val in value.items()
                if key not in {"code", "risk_code", "key", "description", "message",
                               "detail", "note", "severity", "level"}}
        if rest:
            detail = (detail + "；" if detail else "") + _expand_fields(rest)
        severity = str(value.get("severity") or value.get("level") or "")
    else:
        detail = "" if code else _plain_text(value, limit=240)
        severity = ""
    label, kind = _RISK_LABELS.get(code, ("", ""))
    kind = kind or severity
    if label and detail:
        body = f"{label}（{detail}）"
    elif label:
        body = label
    elif detail:
        body = detail
    else:
        # the raw internal code stays visible in the 风险码 column only
        body = "未登记风险项：缺少可读说明，待人工复核"
    hard = _is_hard_risk(code, body, config)
    if not kind:
        kind = "硬阻断" if hard else "待核风险"
    if kind not in body:
        body = f"{body}（{kind}）"
    return body


def _risk_kind(value: Any, config: Any = None) -> str:
    code = _risk_code(value)
    return "硬阻断" if _is_hard_risk(code, _risk_text(value, config), config) else "待核风险"


def _exclusion_reasons(opportunity: Opportunity | None,
                       score: OpportunityScore | None, config: Any) -> list[str]:
    """Only bans / hard exclusions / closed windows / failed qualification exclude an
    opportunity; soft risk codes (e.g. COMPLIANCE_LOW) are *not* exclusion reasons."""
    reasons: list[str] = []
    window = getattr(opportunity, "window_status", None) if opportunity is not None else None
    window_value = _track_value(window) if window is not None else ""
    if window_value in _CLOSED_WINDOW_VALUES:
        reasons.append(f"窗口已{_enum_cn(window)}：只终结本机会，其他机会另行核实")
    if score is None:
        return util.distinct_ordered(reasons)
    qualification = dict(getattr(score, "qualification", {}) or {})
    if str(qualification.get("status", "")).lower() == "fail":
        qualification_reasons = [
            _human_text(item) for item in (qualification.get("reasons") or ())
            if item not in (None, "", {}, [])
        ]
        reasons.extend(qualification_reasons or ["资格不符：未满足资格门槛"])
    for item in getattr(score, "risk", ()) or ():
        code = _risk_code(item)
        text = _risk_text(item, config)
        if _is_hard_risk(code, text, config):
            reasons.append(text)
    return util.distinct_ordered(reasons)


def _opportunity_scope(opportunity: Opportunity | None) -> str:
    if opportunity is None:
        return "—"
    kind = str(getattr(opportunity, "opportunity_type", "") or "")
    if kind == "project_research":
        return "在建工程项目"
    if getattr(opportunity, "project_ref", None):
        return "采购标包" if kind == "procurement_lot" else "项目/标包"
    if kind == "site_research":
        return "执行基地"
    return "主体研究" if _track_value(opportunity.track) == "industry" else "执行单元研究"


def _opportunity_project_label(opportunity: Opportunity | None) -> str:
    if opportunity is None:
        return "—"
    return opportunity.project_ref or (opportunity.title if opportunity.opportunity_type == "project_research" else "—")


def _closed_window_action(opportunity: Opportunity | None) -> str:
    window = getattr(opportunity, "window_status", None)
    if _track_value(window) not in _CLOSED_WINDOW_VALUES:
        return ""
    scope = "本标包" if getattr(opportunity, "project_ref", None) else "本机会"
    state = _enum_cn(window).removeprefix("已")
    return f"{scope}已{state}，停止原新购跟进。后续需求另立机会核实。"


def _active_gaps(gaps: Sequence[Gap], opportunities: Mapping[str, Opportunity]) -> list[Gap]:
    return [gap for gap in gaps
            if getattr(gap, "status", "open") == "open"
            and not _closed_window_action(opportunities.get(str(gap.opportunity_id)))]


def _missing_dimension_names(score: OpportunityScore | None, config: Any) -> list[str]:
    if score is not None and score.s is not None:
        return []
    dimensions = _score_dimensions(score) if score is not None else {}
    return [_dimension_label(config, dimension.value) for dimension in DIMENSIONS
            if getattr(dimensions.get(dimension.value), "anchor", None) is None]


def _next_question(gap: Gap) -> str:
    """One actionable next question derived from the gap (no fabricated facts)."""
    description = getattr(gap, "description", "") or ""
    description = _plain_text(description, limit=200) if description else ""
    if description == "—":
        description = ""
    judgment_key = str(getattr(gap, "judgment_key", "") or "")
    cards = "、".join(getattr(gap, "suggested_cards", ()) or ())
    if cards and description:
        return f"按建议卡 {cards} 补证：{description}"
    if description:
        return f"补证：{description}"
    if judgment_key:
        return f"补证判断键 {judgment_key} 对应的公开原件"
    return "待人工确认下一问题（不得编造事实）"


def _source_status_text(status: Any) -> str:
    """Render one per-source status (dict/serialised object/str) without raw braces."""
    if isinstance(status, Mapping):
        code = str(status.get("status") or status.get("code") or "")
        notes: list[str] = []
        count = status.get("count")
        if isinstance(count, (int, float)) and count:
            notes.append(f"命中 {int(count)}")
        if status.get("limited"):
            notes.append("受限")
        error = status.get("error")
        if error:
            notes.append(_plain_text(error, limit=60))
        if notes:
            return f"{code}（{'，'.join(notes)}）" if code else "（".join(notes)
        return code or _expand_fields(status)
    value = getattr(status, "value", None)
    if value is not None:
        return str(value)
    return _plain_text(status, limit=80)


def _gap_dimension_text(config: Any, gap: Gap) -> str:
    dimension = getattr(gap, "dimension", None)
    if dimension is not None:
        return _dimension_label(config, _track_value(dimension))
    code = str(getattr(gap, "reason_code", "") or "").upper()
    for token, label in (("WINDOW", "窗口"), ("IDENTITY", "主体识别"),
                         ("ENTITY", "主体识别"), ("QUALIF", "资格"),
                         ("CONFLICT", "冲突"), ("DEVICE", "设备表"),
                         ("REVIEW", "人工复核")):
        if token in code:
            return label
    return "—"


def _stop_reason_text(code: str | None) -> str:
    if not code:
        return "—"
    label = reason_label(code)
    return f"{code}（{label}）" if label and label != code else str(code)


def _device_gate_text(score: OpportunityScore | None, config: Any,
                      claim_map: Mapping[str, Claim]) -> str:
    if score is None:
        return "不适用（未评分）"
    dimensions = dict(getattr(score, "dimensions", {}) or {})
    integration = None
    for key, dim_score in dimensions.items():
        name = _track_value(getattr(dim_score, "dimension", None)) if getattr(dim_score, "dimension", None) is not None else str(key)
        if name == Dimension.INTEGRATION.value:
            integration = dim_score
            break
    if integration is None or getattr(integration, "anchor", None) is None:
        return "不适用（集成维度缺证）"
    anchor = int(integration.anchor)
    if anchor <= 3:
        return "不适用（集成维度 ≤3 分，无需设备表）"
    device_table = getattr(config, "device_table", None)
    if device_table is None:
        return "不通过（缺公司设备表版本，4/5 分门槛不成立）"
    rows = []
    for claim_id in getattr(integration, "claim_ids", ()) or ():
        claim = claim_map.get(str(claim_id))
        if claim is not None and getattr(claim, "device_row", None):
            rows.append(claim)
    if not rows:
        return "不通过（未绑定设备表行号，4/5 分门槛不成立）"
    if anchor >= 5:
        return "待核（5 分需联合验证记录，公开材料不足以替代）"
    return "通过（设备表版本与行号已绑定）"


def _dimension_gap_reason(dimension: str, anchor: int | None) -> str:
    if anchor is None:
        return "缺证：无本机会同维度已核证据，按 V2 §4 留空"
    if anchor <= 1:
        return "证据弱：仅有线索或间接提及"
    if anchor == 2:
        return "部分直接证据，尚不足以支撑 3 分"
    if anchor == 3:
        return "已有直接依据，4/5 分需进一步原件"
    return "结论已可复核"


# --------------------------------------------------------------------------- #
# V2 business deliverables: roles / device mapping / interface layers / pilot
# --------------------------------------------------------------------------- #
_ROLE_PENDING = "待核"


def _role_text(value: Any) -> str:
    """Freeze-vault field -> display text; an empty value is always “待核”."""
    if value is None:
        return _ROLE_PENDING
    if isinstance(value, Mapping):
        text = _expand_fields(value)
    elif isinstance(value, (list, tuple, set)):
        parts = [_role_text(item) for item in value]
        text = "、".join(part for part in parts if part and part != _ROLE_PENDING) or _ROLE_PENDING
    else:
        text = _plain_text(value, limit=140)
    text = str(text).strip()
    return text if text and text != "—" else _ROLE_PENDING


def _stage_text(value: Any) -> str:
    """Opportunity.stage is a free string; use the Stage enum label when possible."""
    text = "" if value is None else str(value).strip()
    if not text:
        return _ROLE_PENDING
    try:
        return f"{Stage(text).value_cn}（{text}）"
    except ValueError:  # pragma: no cover - ledger may hold a newer stage name
        return _plain_text(text, limit=60)


def _join_or_pending(values: Any, *, empty: str = _ROLE_PENDING) -> str:
    items: list[str] = []
    for value in values or ():
        text = _role_text(value)
        if text and text != _ROLE_PENDING:
            items.append(text)
    return "、".join(items) if items else empty


def _claim_refs_text(claims: Sequence[Claim]) -> str:
    refs = [_claim_ref(claim, claim.claim_id) for claim in claims]
    return "、".join(util.distinct_ordered(refs)) if refs else "—"


def _device_mapping_lines(*, claims: Sequence[Claim], config: Any) -> list[str]:
    """V2 §6 / device.py: one documented row per claim that carries a device row."""
    device_claims = [
        claim for claim in claims
        if str(getattr(claim, "device_row", "") or "").strip()
        or str(getattr(claim, "device_version", "") or "").strip()
    ]
    if not device_claims:
        return ["- 设备表行：无／不适用：未绑定公司设备表行"
                "（若后续提供设备表，按版本与行号逐项核实）。"]
    lines: list[str] = []
    lines.append("- 设备表逐行映射（版本与行号须回产品册及客户侧接口复核；假设/待核）：")
    rows: list[tuple[Any, ...]] = []
    for claim in sorted(device_claims, key=lambda c: str(getattr(c, "claim_id", ""))):
        try:
            mapping = mapping_from_claim(claim, config)
        except Exception:  # pragma: no cover - defensive: a broken table must not crash the report
            mapping = None
        if mapping is None:
            rows.append((_claim_ref(claim, claim.claim_id), "待核", "待核", "待核",
                         "待核", "待核", "待核", "待核", "待核",
                         "设备表映射失败：待人工复核"))
            continue
        version_row = "｜".join(part for part in (
            f"版本 {mapping.device_version}" if mapping.device_version else "",
            f"行 {mapping.row_no}" if mapping.row_no is not None else "",
        ) if part) or "待核"
        product_parts = [part for part in (mapping.product_line, mapping.model) if part]
        if not product_parts:
            product = "待核"
        elif not mapping.product_line and mapping.row_no is None and str(mapping.model).isdigit():
            # no table loaded: the frozen row number cannot be resolved to a model yet
            product = f"待核（设备表未提供，原记录行号 {mapping.model}）"
        else:
            product = "｜".join(product_parts)
        weakest = _WEAK_LINK_CN.get(str(mapping.weakest_link or ""), str(mapping.weakest_link or ""))
        if weakest and weakest != "待核":
            weakest = f"{weakest}（档 {mapping.weakest_level}）"
        gaps = [_DEVICE_GAP_CN.get(code, str(code)) for code in (mapping.missing or ())]
        notes = [str(note) for note in (mapping.notes or ()) if note]
        pending = "、".join(util.distinct_ordered(gaps)) if gaps else ""
        if notes:
            pending = (pending + "；" if pending else "") + "；".join(notes)
        rows.append((
            _claim_ref(claim, claim.claim_id),
            product,
            version_row,
            _join_or_pending(mapping.sample_forms),
            _join_or_pending(mapping.carriers),
            _join_or_pending(mapping.interfaces, empty="待核（文档未披露，不得按标准名补推）"),
            _join_or_pending(tuple(mapping.software) + tuple(mapping.deployment)),
            _role_text(mapping.page or mapping.source_ref),
            weakest or "待核",
            _role_text(pending) if pending else "无／不适用（文档明示项已具备，仍须联合验证）",
        ))
    lines.extend(_table(
        ["证据 ID", "产品线/型号", "设备表版本/行", "样品形态", "载具", "接口能力",
         "软件/部署", "文档依据页码", "最弱必需环节", "待核项"], rows))
    lines.append("- 设备映射说明：映射只表示产品册明示能力，不等于客户已有资产或接口可用；"
                 "标准协议、演示品牌名与标准名不替代设备表版本与行号（假设/待核）。")
    return lines


def _required_module_lines(opportunity: Opportunity, score: OpportunityScore | None) -> list[str]:
    modules = getattr(opportunity, "required_modules", ()) or ()
    if not modules:
        return ["- 一期必需模块待核，缺少该机会的明确模块登记。"]
    integration = _score_dimensions(score).get(Dimension.INTEGRATION.value) if score is not None else None
    levels = getattr(integration, "required_module_levels", {}) or {}
    rows = [
        (module.name, module.device_version, module.device_row,
         f"{levels[module.name]} 档" if levels.get(module.name) is not None else "待核")
        for module in modules
    ]
    anchor = getattr(integration, "anchor", None)
    if anchor is None or any(levels.get(module.name) is None for module in modules):
        conclusion = "- 一期集成档位待核，需补齐所有必需模块的证据。"
    else:
        weakest = "、".join(_md_plain(module.name) for module in modules if levels[module.name] == anchor)
        conclusion = f"- 一期集成按必需模块 {weakest} 的 {anchor} 档取值。"
    return ["- 一期必需模块核对：",
            *_table(["模块", "设备表版本", "设备行", "已核集成档位"], rows), conclusion]


def _interface_layer_lines(*, claims: Sequence[Claim]) -> list[str] | None:
    """V2 §6 four interface layers; returns None when the evidence carries no INT-L key."""
    layer_keys = {key for _label, key in _INTERFACE_LAYERS}
    if not any(str(getattr(claim, "judgment_key", "") or "") in layer_keys for claim in claims):
        return None
    rows: list[tuple[Any, ...]] = []
    for label, key in _INTERFACE_LAYERS:
        matched = [claim for claim in claims
                   if str(getattr(claim, "judgment_key", "") or "") == key]
        accepted = [claim for claim in matched if _status_value(claim) == ClaimStatus.ACCEPTED.value]
        if accepted:
            result = "已核（已接纳）"
            refs = _claim_refs_text(accepted)
        elif matched:
            states = "、".join(util.distinct_ordered(
                _enum_cn(getattr(claim, "status", None)) for claim in matched))
            result = f"未接纳（{states}）"
            refs = _claim_refs_text(matched)
        else:
            result = "待核"
            refs = "—"
        rows.append((label, key, result, refs))
    return [
        "- 接口四层核对（缺层写“待核”；逐项还须记录版本、授权、厂商支持、数据是否离开客户环境、"
        "失败恢复与验证结果）：",
        *_table(["接口层", "判断键", "核对结果", "证据 ID（文档）"], rows, unabridged_columns=(3,)),
    ]


_PAIN_METRIC_FACTS = {"pain.partial_metric", "pain.quant_hint", "pain.baseline_deadline_impact_owner"}


def _demand_card_lines(*, opportunity: Opportunity, entity: Entity | None,
                       accepted_claims: Sequence[Claim],
                       pain_claims: Sequence[Claim], bottleneck: Claim | None,
                       task_claims: Sequence[Claim],
                       automation_claims: Sequence[Claim], gaps: Sequence[Gap],
                       pilot_plan: _PilotPlan, claim_map: Mapping[str, Claim],
                       config: Any) -> list[str]:
    """Structured demand card (V2 §6 / technical design §6.1)."""
    task = next((claim for claim in task_claims
                 if claim.support == Support.SUPPORT and claim.fact_class in _MATERIAL_TASK_FACTS), None)
    metric = next((claim for claim in pain_claims
                   if claim.support == Support.SUPPORT and claim.fact_class in _PAIN_METRIC_FACTS), None)
    automation = next((claim for claim in automation_claims if claim.support == Support.SUPPORT), None)
    task_text = _plain_text(task.fact, limit=200) if task else "实物任务待核"
    pain_basis = bottleneck or next(iter(pain_claims), None)
    if bottleneck:
        task_text += f"；原件记录的受阻环节为{_plain_text(bottleneck.fact, limit=200)}"
    elif pain_basis:
        task_text += f"；已有流程约束或线索为{_plain_text(pain_basis.fact, limit=200)}"
    metric_text = _plain_text(metric.fact, limit=200) if metric else "指标及影响量待核"
    if automation:
        metric_text += f"；已核自动化基础为{_plain_text(automation.fact, limit=200)}"
    name = entity.canonical_name if entity is not None else opportunity.entity_id
    site = _role_text(getattr(opportunity, "site", None))
    where = (site if site != _ROLE_PENDING
             else f"{_role_text(opportunity.execution_unit)}（具体实验场所/场址待核）")
    buyer = _role_text(getattr(opportunity, "buyer", None))
    baseline_gaps = [str(getattr(gap, "description", "") or "") for gap in gaps[:3]
                     if getattr(gap, "description", "")]
    baseline_text = "；".join(baseline_gaps) if baseline_gaps else "待核（补证队列当前无开放缺口）"
    baseline_text += f"。优先测量口径为{pilot_plan.measurement}"
    basis_ids = util.distinct_ordered(
        claim.claim_id for claim in (task, pain_basis, metric, automation)
        if claim is not None
    )
    task_metric = f"{task_text}；{metric_text}"
    if basis_ids:
        task_metric += f"（本项证据 {_claim_binding_text(basis_ids, claim_map)}）"
    evidence_ids = _claim_binding_text([claim.claim_id for claim in accepted_claims], claim_map)
    phase1_text = f"{pilot_plan.stage}｜{pilot_plan.action}（内部研判，现场另行授权）"
    if pilot_plan.claim_ids:
        phase1_text += f"（本项证据 {_claim_binding_text(pilot_plan.claim_ids, claim_map)}）"
    handoff = _handoff_items(config)
    owner_text = ("售前（presales）：" + "、".join(handoff["presales"]) +
                  "；复核人待指派（假设/待核）")
    rows = [
        ("谁（对象/执行单元）",
         f"{_plain_text(name, limit=120)}｜执行单元 {_role_text(opportunity.execution_unit)}"
         f"｜采购主体 {buyer}"),
        ("在哪里做实验", where),
        ("做什么任务/指标受影响", task_metric),
        ("依据证据 ID", evidence_ids),
        ("缺的基线", baseline_text),
        ("可讨论的一期动作", phase1_text),
        ("负责人/待核", owner_text),
    ]
    return ["- 需求卡（结构化；推断与待核项如下）：",
            *_table(["需求卡字段", "内容"], rows, unabridged_columns=(1,))]


def _handoff_items(config: Any) -> dict[str, list[str]]:
    mapping = _report_map(config).get("role_handoff")
    out: dict[str, list[str]] = {}
    for key, _label in _HANDOFF_ROLES:
        raw = mapping.get(key) if isinstance(mapping, Mapping) else None
        items = [str(item) for item in (raw or ()) if item]
        out[key] = items or list(_HANDOFF_DEFAULTS[key])
    return out


def _pilot_stop_text(config: Any, track: str) -> str:
    playbook = _playbook(config, track)
    conditions = [str(item) for item in (getattr(playbook, "stop_conditions", ()) or ()) if item]
    if conditions:
        return "；".join(conditions)
    return "待核（预算耗尽、访问受限、连续一轮无新增可用事实或质量口径未达成即停止）"


def _evidence_traceability(*, claims: Sequence[Claim], documents: Mapping[str, DocumentVersion],
                           config: Any, cutoff: str | None) -> tuple[int, int, int]:
    """Evidence traceability rate computable from the frozen view alone (V2 §8.3).

    Returns ``(traceable, checked, total)``: of the accepted claims, those with a
    stored document version, a locatable quote (same threshold as the traceability
    check), a locator, a verifiable date and a reviewable access level.
    """
    min_quote = int(_threshold(config, "report.min_quote_chars", 8))
    accepted = [claim for claim in claims
                if _status_value(claim) == ClaimStatus.ACCEPTED.value]
    checked = accepted or list(claims)
    traceable = 0
    for claim in checked:
        document = documents.get(str(getattr(claim, "document_id", "") or ""))
        if document is None:
            continue
        if not str(getattr(claim, "locator", "") or "").strip():
            continue
        quote = str(getattr(claim, "quote", "") or "")
        if len(_norm_quote(quote)) < min_quote:
            continue
        if not evidence_date_is_traceable(claim, document, cutoff):
            continue
        access = _track_value(getattr(document, "access_level", ""))
        if access in ("metadata", "index"):
            continue
        traceable += 1
    return traceable, len(checked), len(claims)


def business_workflow_lines(
    opportunities: Mapping[str, Opportunity], scores: Mapping[str, OpportunityScore],
    claim_map: Mapping[str, Claim], config: Any,
) -> list[str]:
    labels = {"passed": "已核", "pending": "待补证", "waiting": "待前一步", "stopped": "已停止"}
    rows_by_track = {track: [] for track in Track if workflow_enabled(config, track)}
    for opp_id, opportunity in sorted(opportunities.items()):
        track = _track_value(opportunity.track)
        if track not in rows_by_track:
            continue
        rows = rows_by_track[track]
        workflow = getattr(scores.get(opp_id), "business_workflow", None)
        if workflow is None:
            rows.append((opp_id, "尚未形成阶段判断", "待第一步", "待第二步"))
            continue
        cells = []
        for step in (workflow.association, workflow.intent, workflow.need):
            label = labels[step.status]
            if workflow.scope_bound is True:
                if step is workflow.association and step.status == "pending":
                    label = "归属已核，任务待补"
                elif step is workflow.need and step.status == "waiting":
                    label = "可预研，正式需求待核"
            cell = f"{label}｜{step.reason}"
            if step is workflow.intent and workflow.intent_scope:
                cell += f"。原件所述范围为{workflow.intent_scope}"
            if step is workflow.need and workflow.pilot:
                cell += f"。{workflow.pilot.stage}，{workflow.pilot.process}"
            if step.claim_ids:
                cell += f"（{_claim_binding_text(step.claim_ids, claim_map)}）"
            cells.append(cell)
        rows.append((opp_id, *cells))
    lines = []
    for track, rows in rows_by_track.items():
        if rows:
            association = "学者关联信息" if track == Track.ACADEMIC else "产业界信息"
            lines.extend(["", f"### {track.value_cn}机会三步判断", "", *_table(
                ["机会 ID", f"① {association}", "② 自主实验室建设意愿", "③ 自主实验室需求"],
                rows, unabridged_columns=(1, 2, 3),
            ), ""])
    return lines


def business_workflow_wait_reason(score: OpportunityScore | None) -> str:
    workflow = getattr(score, "business_workflow", None)
    if workflow is None:
        return "尚未形成三步判断"
    if workflow.scope_bound is not None:
        if workflow.stopped:
            stopped = workflow.association if workflow.association.status == "stopped" else workflow.intent
            return stopped.reason
        steps = (workflow.association, workflow.intent, workflow.need)
        pending = [f"{order} {step.reason.rstrip('。')}" for order, step in zip("①②③", steps)
                   if step.status != "passed"
                   or (step is workflow.intent and workflow.association.status != "passed")]
        return "。".join(pending) if pending else workflow.need.reason
    if workflow.association.status != "passed":
        return workflow.association.reason
    if workflow.intent.status != "passed":
        return workflow.intent.reason
    return workflow.need.reason


def _handoff_and_pilot_lines(*, config: Any, track: str, claims: Sequence[Claim],
                             documents: Mapping[str, DocumentVersion],
                             claim_map: Mapping[str, Claim], pilot_plans: Mapping[str, _PilotPlan],
                             cutoff: str | None) -> list[str]:
    """V2 §8: touch-before-preparation roles, pilot card template and metrics."""
    lines: list[str] = []
    handoff = _handoff_items(config)
    lines.append("### 8.1 触达前准备与角色交付物（取自 report_map.role_handoff）")
    lines.extend(_table(
        ["角色", "交付物", "当前状态/待核"],
        [(label, "、".join(handoff[key]), _HANDOFF_STATUS[key])
         for key, label in _HANDOFF_ROLES]))
    lines.append("")

    if workflow_enabled(config, track) and not pilot_plans:
        lines.extend(["### 8.2 试点边界", "", "- 本轨尚未形成可讨论的试点边界，待补证项见三步判断表。", ""])
    else:
        pilot_config = _report_map(config).get("pilot_card")
        pilot_config = pilot_config if isinstance(pilot_config, Mapping) else {}
        baseline_fields = [str(item) for item in (pilot_config.get("baseline_fields") or ()) if item]
        if not baseline_fields:
            baseline_fields = [name for name, _rule in _PILOT_BASELINE]
        rule_by_name = {name: rule for name, rule in _PILOT_BASELINE}
        lines.append("### 8.2 试点卡模板（无数据字段一律“待采集（假设/待核）”，不得虚构数值）")
        pilot_rows: list[tuple[Any, ...]] = []
        for name in baseline_fields:
            rule = rule_by_name.get(name, "双方确认口径后再采集")
            pilot_rows.append((f"基线：{name}", f"{_PILOT_PENDING}：{rule}"))
        pilot_rows.extend([
            ("首个小试范围",
             f"{_PILOT_PENDING}：一类样品＋一个表征环节；具体仪器、载具与接口须回设备表及客户侧核实"),
            ("成功指标",
             str(pilot_config.get("success_metric")
                 or "周转改善率=（基线时长－试点时长）÷基线时长；"
                    "返测率=返测批数÷测试批数；无基线不承诺比值与 7×24 小时运行")),
            ("停止条件", str(pilot_config.get("stop_condition") or _pilot_stop_text(config, track))),
            ("责任角色",
             str(pilot_config.get("owner")
                 or "试点（客户与售前双方）；研究员/BD/售前按 8.1 交付物准备")),
            ("复核日",
             str(pilot_config.get("review")
                 or "待指派（假设/待核）：触达前复核活动状态并登记日期")),
        ])
        lines.extend(_table(["试点卡字段", "当前值 / 采集口径"], pilot_rows))
        lines.append("")
    if pilot_plans:
        lines.append("#### 按机会核对试点边界")
        lines.extend(_table(
            ["机会 ID", "阶段与工序", "一期动作", "优先测量口径", "异常接管", "停止条件", "证据 ID"],
            [(opp_id, f"{plan.stage}｜{plan.process}", plan.action, plan.measurement, plan.takeover,
              plan.stop, _claim_binding_text(plan.claim_ids, claim_map))
             for opp_id, plan in sorted(pilot_plans.items())], unabridged_columns=(2, 3, 4, 5, 6),
        ))
        lines.append("")

    traceable, checked, total = _evidence_traceability(
        claims=claims, documents=documents, config=config, cutoff=cutoff)
    if checked:
        rate = traceable / checked * 100.0
        rate_value = f"{traceable}/{checked} = {rate:.1f}%"
        rate_rule = (f"已接纳证据中具备 document_id、可定位原文摘记、页面/段落定位、可核日期依据与"
                     f"可复核读取层级的条数 ÷ 已接纳条数；冻结证据共 {total} 条")
    else:
        rate_value = "无／不适用"
        rate_rule = f"本批无冻结证据，无法计算；冻结证据共 {total} 条"
    metric_rows: list[tuple[Any, ...]] = [
        ("证据可追溯率（本批自动计算）", rate_value, rate_rule),
    ]
    metric_rows.extend((name, "无／不适用", reason) for name, reason in _UNCOMPUTABLE_METRICS)
    lines.append("### 8.3 本批可自动计算的验收指标")
    lines.extend(_table(["验收指标", "本批值", "口径与说明"], metric_rows))
    return lines


# --------------------------------------------------------------------------- #
# section renderers
# --------------------------------------------------------------------------- #
def _render_header(*, run: Any, config: Any, track: str, generated_at: str) -> list[str]:
    title = _track_title(config, track)
    config_digest = getattr(run, "config_digest", "") or getattr(config, "digest", "") or "—"
    device_table_version = getattr(run, "device_table_version", None) or "无／不适用（本批未提供公司设备表）"
    roster_version = getattr(run, "roster_version", "") or "未标注"
    generated = generated_at or "未提供"
    return [
        f"# {title}八节报告",
        "",
        f"- 批次 run_id：{_md_plain(getattr(run, 'run_id', '—'))}",
        f"- 研究截止日：{_md_plain(getattr(run, 'cutoff_date', '—'))}"
        f"（时区 {_md_plain(getattr(run, 'cutoff_tz', '—'))}）",
        f"- 生成时间：{_md_plain(generated)}",
        f"- 名单版本：{_md_plain(roster_version)}；规则摘要：{_md_plain(config_digest)}",
        f"- 设备表版本：{_md_plain(device_table_version)}",
        "- 说明：本报告只读取冻结账本字段，事实与推断分列；推断一律标注“假设/待核”，"
        "不包含模型逐步推理。",
        "",
    ]


def _receipt_for_track(receipt: Any, track: str) -> Mapping[str, Any]:
    """Resolve the per-track receipt from a single-track or combined payload."""
    if not isinstance(receipt, Mapping):
        return {}
    nested = receipt.get("receipts")
    if isinstance(nested, Mapping):
        candidate = nested.get(track)
        return candidate if isinstance(candidate, Mapping) else {}
    return receipt


def _render_section_intake(*, run: Any, receipt: Mapping[str, Any], config: Any) -> list[str]:
    section = _section(config, "intake")
    lines: list[str] = []
    if not receipt:
        lines.append(_empty_marker(config, "intake"))
        return lines
    fields = list(section.get("fields") or [])
    values = {
        "run_id": getattr(run, "run_id", "—"),
        "cutoff_date": getattr(run, "cutoff_date", "—"),
        "cutoff_tz": getattr(run, "cutoff_tz", "—"),
        "tracks": "、".join(str(t) for t in (getattr(run, "tracks", ()) or ())) or "—",
        "material_scope": "、".join(str(s) for s in (getattr(run, "material_scope", ()) or ()))
        or "无／不适用（未限定）",
        "roster_version": getattr(run, "roster_version", "") or "未标注",
        "config_digest": getattr(run, "config_digest", "") or getattr(config, "digest", "") or "—",
        "device_table_version": getattr(run, "device_table_version", None) or "无／不适用",
        "raw_rows": receipt.get("raw_rows", "—"),
        "valid_entities": receipt.get("valid_entities", "—"),
        "duplicate_rows": receipt.get("duplicate_rows", "—"),
        "clarify_rows": receipt.get("clarify_rows", "—"),
        "unsupported_rows": receipt.get("unsupported_rows", "—"),
        "not_sampled_rows": receipt.get("not_sampled_rows", "—"),
        "opportunity_splits": receipt.get("opportunity_splits", "—"),
        "sampling_note": receipt.get("sampling_note", "—"),
    }
    rows = [(field_name, values[field_name]) for field_name in fields if field_name in values]
    lines.extend(_table(["字段", "值"], rows))
    closure_ok = bool(receipt.get("closure_ok"))
    equation = receipt.get("closure_equation") or ""
    lines.append("")
    lines.append(f"- 回执闭合：{'通过' if closure_ok else '未通过（需复核）'}；{_md_plain(equation)}")
    if receipt.get("tracks"):
        lines.append(f"- 路径：{_md_plain('、'.join(str(t) for t in receipt['tracks']))}")
    if receipt.get("revenue_scope"):
        label = {"group": "合并（group）", "entity": "单体（entity）"}.get(
            str(receipt["revenue_scope"]), str(receipt["revenue_scope"]))
        lines.append(f"- 产业营收口径：{_md_plain(label)}；财年 2025；币种 CNY")
    sheets = list(receipt.get("sheets") or [])
    if sheets:
        lines.append("")
        lines.append("### 1.1 分表计数")
        lines.extend(_table(
            ["工作表", "类型", "原始行", "有效", "重复", "待澄清", "暂不支持"],
            [(item.get("sheet"), item.get("kind"), item.get("raw_rows"), item.get("valid"),
              item.get("duplicates"), item.get("clarify"), item.get("unsupported"))
             for item in sheets]))
    clarifications = list(receipt.get("clarifications") or [])
    if clarifications:
        lines.append("")
        lines.append(f"### 1.2 待澄清项（{len(clarifications)} 条，受影响行暂停、不建机会）")
        lines.extend(_table(
            ["工作行号", "姓名/对象", "单位", "原因"],
            [(f"{item.get('sheet')}!{item.get('row_no')}", item.get("name"), item.get("unit"),
              item.get("reason")) for item in clarifications[:20]]))
        if len(clarifications) > 20:
            lines.append(f"（仅列前 20 条，其余 {len(clarifications) - 20} 条见回执明细。）")
    unsupported = list(receipt.get("unsupported") or [])
    if unsupported:
        lines.append("")
        lines.append(f"### 1.3 暂不支持（{len(unsupported)} 条）")
        lines.extend(_table(
            ["工作行号", "说明", "原文"],
            [(f"{item.get('sheet')}!{item.get('row_no')}", item.get("reason"),
              " / ".join(item.get("cells") or [])) for item in unsupported[:20]]))
        if len(unsupported) > 20:
            lines.append(f"（仅列前 20 条，其余 {len(unsupported) - 20} 条见回执明细。）")
    warnings = [str(item) for item in (receipt.get("warnings") or [])]
    if warnings:
        lines.append("")
        lines.append("### 1.4 告警")
        lines.extend(f"- {_md_plain(item, limit=400)}" for item in warnings)
    return lines


def _academic_gate_text(entity: Entity) -> str:
    status = str(entity.identity_status or "pending")
    label = {"verified": "身份已核实", "pending": "身份待核", "ambiguous": "身份存疑"}.get(status, status)
    return f"{label}（{entity.identity_status}）"


def _render_section_profile(*, entities: Sequence[Entity], opportunities: Sequence[Opportunity],
                            score_map: Mapping[str, OpportunityScore],
                            receipt: Mapping[str, Any], config: Any) -> list[str]:
    lines: list[str] = []
    opp_by_entity: dict[str, Opportunity] = {}
    for opportunity in sorted(opportunities, key=lambda o: o.opportunity_id):
        opp_by_entity.setdefault(str(opportunity.entity_id), opportunity)
    researched = [entity for entity in entities
                  if str(entity.entity_id) in opp_by_entity]
    if not researched:
        lines.append(_empty_marker(config, "profile"))
        if opportunities:
            lines.append(f"- 已有 {len(opportunities)} 个机会，但冻结视图未提供对应对象画像。")
        return lines
    rows = []
    for entity in sorted(researched, key=lambda e: e.entity_id):
        opportunity = opp_by_entity.get(str(entity.entity_id))
        score = score_map.get(opportunity.opportunity_id) if opportunity is not None else None
        execution_unit = (opportunity.execution_unit if opportunity is not None
                          else entity.primary_unit or entity.group_name or "—")
        experiment_stage = opportunity.experiment_stage if opportunity is not None else "待定位"
        gate = _qualification_text(score) if score is not None else "未评估（未评分）"
        exclusion = _exclusion_reasons(opportunity, score, config)
        if entity.track == Track.ACADEMIC:
            gate = f"{_academic_gate_text(entity)}；资格{gate}"
        rows.append((entity.entity_id, entity.canonical_name, entity.track.value_cn,
                     execution_unit, experiment_stage, entity.identity_status,
                     gate, "；".join(exclusion) if exclusion else "—"))
    lines.extend(_table(
        ["对象 ID", "规范名", "路径", "执行单元", "实验环节", "身份状态", "准入门槛", "排除原因"],
        rows))
    not_sampled = len(entities) - len(researched)
    lines.append("")
    lines.append(f"- 有效对象 {len(entities)} 个；抽中并建机会 {len(researched)} 个；"
                 f"未抽中 {not_sampled} 个记为未评估，不进入画像、评分与名单。")
    clarifications = list((receipt or {}).get("clarifications") or [])
    if clarifications:
        lines.append(f"- 澄清项：本批 {len(clarifications)} 条待澄清行不进入有效对象、不建机会"
                     "（明细见第 1 节 1.2）。")
    lines.append(f"- 执行单元合计：{len(opportunities)} 个机会（每个被抽中对象 1 条初始机会）。")
    entity_index = {str(entity.entity_id): entity for entity in entities}
    lines.append("")
    lines.append("### 2.1 采购决策角色（每机会一行；空值一律“待核”，仅作核验模板）")
    role_rows = []
    for opportunity in sorted(opportunities, key=lambda opp: str(opp.opportunity_id)):
        entity = entity_index.get(str(opportunity.entity_id))
        role_rows.append((
            opportunity.opportunity_id,
            _role_text(entity.canonical_name if entity is not None else None),
            _role_text(opportunity.execution_unit),
            _stage_text(getattr(opportunity, "stage", None)),
            *(_role_text(getattr(opportunity, attribute, None))
              for _label, attribute in _ROLE_COLUMNS[1:]),
        ))
    headers = ["机会 ID", "对象", "执行单元"] + [label for label, _attribute in _ROLE_COLUMNS]
    lines.extend(_table(headers, role_rows))
    lines.append("")
    lines.append("- 角色字段取自冻结机会记录：使用部门、仪器管理方、预算或采购归口、信息与安全评审方；"
                 "未填写写“待核”。角色仅作核验模板，不能反推真实审批链（假设/待核）。")
    return lines


def _paper_manual_review_section(observations: Sequence[ToolObservation],
                                 documents: Sequence[DocumentVersion], cutoff: str | None) -> list[str]:
    from ..academic_papers import paper_manual_review_rows, paper_original_review_rows

    lines = []
    if originals := paper_original_review_rows(observations, documents):
        lines.extend(["### 实验原件及待核问题", "",
                      "每行对应同一论文。实验线索供继续核查，评分以通过核验的事实为准。", "",
                      *_table(["机会", "论文", "链接", "原件与观察", "原文线索", "待核问题"], originals), ""])
    rows = paper_manual_review_rows(observations, documents, cutoff=cutoff)
    if not rows:
        return lines
    return [*lines, "### 实验相关论文线索｜人工复核", "",
            "题名与摘要供核对样品、制备、测量和执行方。待复核线索供人工查证。", "",
            *_table(["机会", "论文", "链接", "日期", "观察与来源", "线索类型", "摘要摘记", "复核问题"], rows), ""]


def _render_section_research(*, tasks: Sequence[QueryTask], observations: Sequence[ToolObservation],
                             claims: Sequence[Claim], doc_map: Mapping[str, DocumentVersion],
                             claim_map: Mapping[str, Claim], config: Any, track: str = "",
                             cutoff: str | None = None) -> list[str]:
    lines: list[str] = []
    empty = not (tasks or observations or claims)
    if empty:
        lines.extend([_empty_marker(config, "research"), ""])
    lines.append("### 3.1 检索任务")
    lines.extend(_table(
        ["任务 ID", "机会 ID", "卡号", "尝试版本", "目标缺口", "工具", "来源", "状态", "停止原因"],
        [(task.task_id, task.opportunity_id, task.card_id, task.query_version, task.target_gap,
          task.tool, "、".join(task.sources) or "—", _enum_cn(task.status),
          _stop_reason_text(task.stop_reason))
         for task in sorted(tasks, key=lambda t: (t.opportunity_id, t.task_id))]))
    if empty:
        return lines
    if not tasks:
        lines.extend(["", _sub_empty(config, "research", "未执行检索任务")])
    lines.append("")
    if observations:
        lines.append("### 3.2 来源观察")
        rows = []
        for observation in sorted(observations, key=lambda o: (o.opportunity_id, o.observation_id)):
            per_source = dict(getattr(observation, "per_source", {}) or {})
            source_bits = [f"{source_id}:{_source_status_text(per_source[source_id])}"
                           for source_id in sorted(per_source, key=str)]
            rows.append((observation.observation_id, observation.task_id or "—",
                         _enum_cn(observation.status), "、".join(source_bits) or "—",
                         len(getattr(observation, "items", ()) or ()),
                         getattr(observation, "request_count", 0),
                         _stop_reason_text(getattr(observation, "stop_reason", None))))
        lines.extend(_table(
            ["观察 ID", "任务 ID", "观察状态", "逐源状态", "命中数", "请求数", "停止原因"], rows))
    else:
        lines.append("### 3.2 来源观察")
        lines.append(_sub_empty(config, "research", "无来源观察记录"))
    lines.append("")
    if track == "academic":
        lines.extend(_paper_manual_review_section(observations, list(doc_map.values()), cutoff))
    if doc_map:
        lines.append("### 3.3 原件版本")
        lines.extend(_table(
            ["文档版本", "发布者", "发布日", "读取层级", "来源家族", "文档类型",
             "原始链接", "事件日", "财年", "抓取日"],
            [(document.document_id, document.publisher or "—", document.publish_date or "—",
              _document_access_label(document), document.source_family or "—",
              _enum_cn(document.doc_type),
              document.url or "—",
              getattr(document, "event_date", None) or "—",
              getattr(document, "fiscal_year", None) or "—",
              getattr(document, "fetched_at", None) or "—")
             for document in sorted(doc_map.values(), key=lambda d: d.document_id)]))
    else:
        lines.append("### 3.3 原件版本")
        lines.append(_sub_empty(config, "research", "无已保存原件"))
    lines.append("")
    if claims:
        lines.append("### 3.4 证据台账")
        lines.extend(_table(
            ["证据 ID", "机会 ID", "判断键", "维度", "支持/反证/背景", "状态", "置信", "理由码",
             "来源类型", "来源名称"],
            [(claim.claim_id, claim.opportunity_id, claim.judgment_key,
              _enum_cn(getattr(claim, "dimension", None)),
              _enum_cn(getattr(claim, "support", None)),
              _enum_cn(claim.status), _enum_cn(claim.confidence),
              _stop_reason_text(claim.reason_code),
              _enum_cn(getattr(doc_map.get(str(claim.document_id)), "doc_type", None))
              if doc_map.get(str(claim.document_id)) is not None else "待核",
              _role_text(getattr(doc_map.get(str(claim.document_id)), "publisher", None))
              if doc_map.get(str(claim.document_id)) is not None else "待核")
             for claim in sorted(claims, key=lambda c: (c.opportunity_id, c.claim_id))]))
        lines.append("")
        lines.append("原文摘记与定位（每条均带 document_id）：")
        for claim in sorted(claims, key=lambda c: c.claim_id):
            document_id = claim.document_id
            for number, citation in enumerate(claim.citations, start=1):
                lines.append(
                    f"- {claim.claim_id}｜opportunity {claim.opportunity_id}｜document {document_id}｜"
                    f"引文 {number}｜定位 {_md_plain(citation.locator) or '—'}｜“{_md_plain(citation.quote)}”")
    else:
        lines.append("### 3.4 证据台账")
        lines.append(_sub_empty(config, "research", "无已核证据"))
    return lines


def _render_section_scoring(*, scores: Mapping[str, OpportunityScore],
                            entities: Mapping[str, Entity], opp_map: Mapping[str, Opportunity],
                            claim_map: Mapping[str, Claim], config: Any,
                            track: str) -> list[str]:
    lines: list[str] = []
    if not scores:
        lines.append(_empty_marker(config, "scoring"))
        return lines
    weights = _weights(config, track)
    for index, opp_id in enumerate(sorted(scores), start=1):
        score = scores[opp_id]
        opportunity = opp_map.get(opp_id)
        entity = entities.get(str(opportunity.entity_id)) if opportunity is not None else None
        execution_unit = opportunity.execution_unit if opportunity is not None else "—"
        entity_name = entity.canonical_name if entity is not None else "—"
        lines.append(f"### 4.{index} 机会 {opp_id}（{_md(entity_name)}｜执行单元 {_md(execution_unit)}）")
        dimensions = _score_dimensions(score)
        rows = []
        for dimension in DIMENSIONS:
            dim_score = dimensions.get(dimension.value)
            anchor = getattr(dim_score, "anchor", None) if dim_score is not None else None
            weight = weights.get(dimension.value)
            contribution = (weight * int(anchor) / 5) if (weight is not None and anchor is not None) else None
            claim_ids = [str(cid) for cid in (getattr(dim_score, "claim_ids", ()) or ())] if dim_score is not None else []
            rows.append((_dimension_label(config, dimension.value), weight if weight is not None else "—",
                         _fmt_num(anchor), _fmt_num(contribution) if contribution is not None else "缺证",
                         _claim_binding_text(claim_ids, claim_map),
                         _enum_cn(getattr(dim_score, "confidence", None)) if dim_score is not None else "—"))
        lines.extend(_table(["维度", "权重", "锚点", "加权贡献", "证据 ID（文档）", "维度置信"],
                            rows, unabridged_columns=(4,)))
        evidence_digest = getattr(score, "evidence_digest", "") or "—"
        lines.append("")
        lines.append(
            f"- 总分 S：{_fmt_num(getattr(score, 's', None))}；下限 L：{_fmt_num(getattr(score, 'l', None))}；"
            f"上限 U：{_fmt_num(getattr(score, 'u', None))}；覆盖率：{_fmt_num(getattr(score, 'coverage', None))}；"
            f"机会置信：{_enum_cn(getattr(score, 'confidence', None))}；"
            f"证据摘要：{_md_plain(evidence_digest, limit=80)}")
        if getattr(score, "s", None) is None:
            lines.append("- 本机会未形成正式总分（缺维度）：按 V2 §4 保留区间，不赋销售名次。")
        lines.append(
            f"- 设备表门：{_md_plain(_device_gate_text(score, config, claim_map))}")
        bound: list[str] = []
        for dimension in DIMENSIONS:
            dim_score = dimensions.get(dimension.value)
            if dim_score is None:
                continue
            for claim_id in getattr(dim_score, "claim_ids", ()) or ():
                bound.append(_claim_ref(claim_map.get(str(claim_id)), str(claim_id)))
        if bound:
            lines.append(f"- 证据—文档绑定：{'、'.join(util.distinct_ordered(bound))}")
        lines.append("")
    return lines


def _tiered_scores(scores: Mapping[str, OpportunityScore]) -> list[OpportunityScore]:
    def sort_key(score: OpportunityScore) -> tuple:
        tier_value = _track_value(score.tier) if score.tier is not None else ""
        tier_rank = _TIER_ORDER.get(tier_value, 9)
        rank = score.rank if score.rank is not None else 10 ** 6
        primary = score.s if score.s is not None else (score.u if score.u is not None else -1)
        return (tier_rank, rank, -float(primary), str(score.opportunity_id))

    return sorted(scores.values(), key=sort_key)


def _window_deadline_text(opportunity: Opportunity | None, cutoff: str | None) -> str:
    deadline = getattr(opportunity, "window_deadline", None)
    if not deadline:
        return "—"
    label = f"{deadline}（{getattr(opportunity, 'window_tz', '') or '时区待核'}）"
    if util.deadline_state(deadline, cutoff) == "due_today":
        label += "，当日时刻待核"
    return label


def _render_section_tiers(*, scores: Mapping[str, OpportunityScore],
                          entities: Mapping[str, Entity], opp_map: Mapping[str, Opportunity],
                          claim_map: Mapping[str, Claim], config: Any, cutoff: str | None) -> list[str]:
    lines: list[str] = []
    if not scores:
        lines.append(_empty_marker(config, "tiers"))
        return lines
    # V2 §4: one representative opportunity per entity (never merge dimension maxima).
    representatives = representative_scores(scores, opp_map)
    rows = []
    bindings: list[str] = []
    for score in _tiered_scores(scores):
        opp_id = str(score.opportunity_id)
        opportunity = opp_map.get(opp_id)
        entity = entities.get(str(opportunity.entity_id)) if opportunity is not None else None
        total = score.s
        closed_action = _closed_window_action(opportunity)
        if total is not None:
            total_text = _fmt_num(total)
        elif closed_action:
            total_text = "无正式分"
        else:
            total_text = f"{_fmt_num(score.l)}–{_fmt_num(score.u)}"
        qualification = _qualification_text(score)
        risk_items = list(getattr(score, "risk", ()) or ())
        risk = ("；".join(_risk_text(item, config) for item in risk_items)
                if risk_items else "—")
        ordering = getattr(score, "ordering", {}) or {}
        ordering_text = json.dumps(ordering, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":"), default=str) if ordering else "—"
        window = getattr(opportunity, "window_status", None) if opportunity is not None else None
        entity_id = str(getattr(opportunity, "entity_id", "") or "") if opportunity is not None else ""
        if entity_id:
            representative = "是" if representatives.get(entity_id) == opp_id else "否"
        else:
            representative = "待核"
        rows.append((_enum_cn(score.tier) if score.tier is not None else "未分档",
                     score.rank if score.rank is not None else "—（无正式分）",
                     opp_id,
                     entity.canonical_name if entity is not None else "—",
                     opportunity.execution_unit if opportunity is not None else "—",
                      _opportunity_scope(opportunity), _opportunity_project_label(opportunity),
                     total_text,
                     _enum_cn(getattr(score, "confidence", None)),
                     _enum_cn(window),
                     _window_deadline_text(opportunity, cutoff),
                     qualification, risk, ordering_text, representative))
        bound: list[str] = []
        for dim_score in _score_dimensions(score).values():
            for claim_id in getattr(dim_score, "claim_ids", ()) or ():
                bound.append(_claim_ref(claim_map.get(str(claim_id)), str(claim_id)))
        if bound:
            bindings.append(f"- {opp_id}：{'、'.join(util.distinct_ordered(bound))}")
    lines.extend(_table(
         ["档位", "名次", "机会 ID", "对象", "执行单元", "研究范围", "项目/标包", "总分/区间", "置信", "窗口", "窗口截止日",
         "资格", "风险", "排序键", "代表机会（是/否）"], rows))
    if bindings:
        lines.append("")
        lines.append("结论证据绑定（claim_id｜document_id）：")
        lines.extend(bindings)
    lines.append("")
    lines.append("- 排序键：总分降序 → 置信度 → 最新有效证据发布日 → 痛点分 → 合规风险 → 机会 ID；"
                 "无正式分者排在档末，不赋销售名次。")
    lines.append("- 同一对象仅一条代表机会，不合并不同机会各维最高分；代表机会按正式总分、置信、"
                 "最新有效证据发布日、痛点分与机会 ID 确定性选取，其余机会只保留在明细。")
    return lines


def _accepted_claims(claims: Sequence[Claim]) -> list[Claim]:
    return [claim for claim in claims
            if _status_value(claim) == ClaimStatus.ACCEPTED.value]


def _scenario_for(config: Any, material_direction: str | None) -> Any:
    scenarios = getattr(config, "scenarios", None)
    if not isinstance(scenarios, Mapping) or not material_direction:
        return None
    target = util.norm_for_match(material_direction)
    for scenario_id in sorted(scenarios, key=str):
        scenario = scenarios[scenario_id]
        name = util.norm_for_match(getattr(scenario, "material_direction", "") or "")
        if name and (name in target or target in name):
            return scenario
    # The input list may name a material category rather than the full scenario
    # title ("高分子与工程塑料" vs "高分子、涂层与薄膜"); map by stable keywords.
    keyword_map = (
        ("SC17", ("电池", "正极", "负极", "电解质", "电芯")),
        ("SC18", ("催化", "多孔", "分子筛", "吸附", "比表面")),
        ("SC19", ("高分子", "聚合物", "涂层", "薄膜", "塑料", "树脂", "弹性体")),
        ("SC20", ("半导体", "电子化学", "光刻", "硅片", "晶圆", "靶材")),
        ("SC21", ("纳米", "分散", "浆料", "粉体分散")),
        ("SC22", ("合金", "金属", "热处理", "钢铁", "铝", "镁", "钛")),
        ("SC23", ("陶瓷", "粉体", "烧结", "无机非金属")),
    )
    for scenario_id, keywords in keyword_map:
        scenario = scenarios.get(scenario_id)
        if scenario is None:
            continue
        if any(util.norm_for_match(keyword) in target for keyword in keywords):
            return scenario
    return None


def _render_section_matching(*, claims: Sequence[Claim], scores: Mapping[str, OpportunityScore],
                             entities: Mapping[str, Entity], opp_map: Mapping[str, Opportunity],
                             claim_map: Mapping[str, Claim], gaps: Sequence[Gap],
                             config: Any, track: str, pilot_plans: Mapping[str, _PilotPlan]) -> list[str]:
    lines: list[str] = []
    accepted = _accepted_claims(claims)
    interesting = [claim for claim in accepted
                   if _track_value(getattr(claim, "dimension", None))
                   in (Dimension.PAIN.value, Dimension.WILLINGNESS.value,
                       Dimension.AUTOMATION.value, Dimension.DIRECTION.value,
                       Dimension.INTEGRATION.value)]
    layer_keys = {key for _label, key in _INTERFACE_LAYERS}
    extra_opps: dict[str, list[Claim]] = {}
    for claim in claims:
        has_device = bool(str(getattr(claim, "device_row", "") or "").strip()
                          or str(getattr(claim, "device_version", "") or "").strip())
        has_layer = str(getattr(claim, "judgment_key", "") or "") in layer_keys
        if has_device or has_layer:
            extra_opps.setdefault(str(claim.opportunity_id), []).append(claim)
    planned_opps = {opp_id for opp_id, opportunity in opp_map.items() if getattr(opportunity, "required_modules", ())}
    staged = workflow_enabled(config, track)
    if not interesting and not extra_opps and not planned_opps and not (staged and opp_map):
        lines.append(_empty_marker(config, "matching"))
        return lines
    affected_opps = {str(claim.opportunity_id) for claim in interesting} | set(extra_opps) | planned_opps
    if staged:
        affected_opps |= set(opp_map)
    handoff = _handoff_items(config)
    owner = "售前（presales）" + (f"：{'、'.join(handoff['presales'])}"
                                  if handoff["presales"] else "")
    for index, opp_id in enumerate(sorted(affected_opps), start=1):
        opportunity = opp_map.get(opp_id)
        entity = entities.get(str(opportunity.entity_id)) if opportunity is not None else None
        heading = entity.canonical_name if entity is not None else opp_id
        lines.append(f"### 6.{index} 机会 {opp_id}（{_md(heading)}）")
        closed_action = _closed_window_action(opportunity)
        if closed_action:
            lines.extend([f"- 项目/标包 {_md_plain(getattr(opportunity, 'project_ref', None) or '—')}。{closed_action}", ""])
            continue
        if staged and opp_id not in pilot_plans:
            score = scores.get(opp_id)
            workflow = getattr(score, "business_workflow", None)
            stopped = workflow is not None and workflow.stopped
            label = "需求判断已停止" if stopped else "需求方案待放行"
            lines.extend([f"- {label}。{business_workflow_wait_reason(score)}。", ""])
            continue
        all_opp_claims = sorted(
            (claim for claim in claims if str(claim.opportunity_id) == opp_id),
            key=lambda c: str(c.claim_id))
        accepted_for_opp = [claim for claim in all_opp_claims
                            if _status_value(claim) == ClaimStatus.ACCEPTED.value]
        score = scores.get(opp_id)
        pain_claims = _matching_claims(accepted_for_opp, score, Dimension.PAIN)
        bottleneck = next((claim for claim in pain_claims
                           if claim.support == Support.SUPPORT and claim.fact_class in _BOTTLENECK_FACTS), None)
        if bottleneck is not None:
            lines.append(
                f"- 痛点事实：{_md_plain(bottleneck.fact)}（{_claim_ref(bottleneck, bottleneck.claim_id)}）")
            lines.append("- 瓶颈判断：已定位公开原件记载的受阻环节，试点前核对实际基线和责任单元。")
        elif pain_claims:
            claim = pain_claims[0]
            lines.append(
                f"- 流程约束或线索：{_md_plain(claim.fact)}（{_claim_ref(claim, claim.claim_id)}）")
            lines.append("- 瓶颈判断：待核实际受阻环节和影响范围。")
        else:
            lines.append("- 痛点事实：无／不适用：本机会尚无已核痛点证据，不产生高通量实物痛点分。")
            lines.append("- 瓶颈判断：无／不适用：待补证。")
        scenario = _scenario_for(config, getattr(entity, "material_direction", None) if entity is not None else None)
        if scenario is not None:
            lines.append(
                f"- 材料场景参考（仅供补证查找）：{_md_plain(getattr(scenario, 'phase1_config', '') or '待补', limit=320)}"
                f"（场景 {getattr(scenario, 'scenario_id', '')}）")
            scenario_cards = "、".join(getattr(scenario, "cards", ()) or ())
            if scenario_cards:
                lines.append(f"- 场景建议卡号：{scenario_cards}")
        else:
            lines.append("- 材料场景参考待核，先按已核工序准备补证。")
        if score is not None:
            dimensions = _score_dimensions(score)
            weakest = None
            for dimension in DIMENSIONS:
                dim_score = dimensions.get(dimension.value)
                anchor = getattr(dim_score, "anchor", None) if dim_score is not None else None
                weight = _weights(config, track).get(dimension.value, 0)
                if anchor is None or int(anchor) <= 2:
                    if weakest is None or weight > weakest[1]:
                        weakest = (dimension, weight, anchor)
            if weakest is not None:
                dimension, weight, anchor = weakest
                lines.append(
                    f"- 最弱环节：{_dimension_label(config, dimension.value)}"
                    f"（权重 {weight}%，锚点 {_fmt_num(anchor)}）；{_dimension_gap_reason(dimension.value, anchor)}")
            else:
                lines.append("- 最弱环节：无／不适用：七维均已有 ≥3 分证据。")
        opp_gaps = sorted(
            (gap for gap in gaps if str(gap.opportunity_id) == opp_id),
            key=lambda gap: (-float(getattr(gap, "priority", 0) or 0), str(gap.gap_id)))
        if opportunity is not None:
            lines.extend(_required_module_lines(opportunity, score))
            lines.extend(_demand_card_lines(
                opportunity=opportunity, entity=entity, accepted_claims=accepted_for_opp,
                pain_claims=pain_claims, bottleneck=bottleneck,
                task_claims=_matching_claims(accepted_for_opp, score, Dimension.DIRECTION),
                automation_claims=_matching_claims(accepted_for_opp, score, Dimension.AUTOMATION),
                gaps=opp_gaps, pilot_plan=pilot_plans[opp_id], claim_map=claim_map, config=config))
        else:
            lines.append("- 需求卡：无／不适用：冻结视图未提供本机会对象记录，待人工补录。")
        lines.extend(_device_mapping_lines(claims=all_opp_claims, config=config))
        layer_lines = _interface_layer_lines(claims=all_opp_claims)
        if layer_lines is None:
            lines.append("- 接口核查：待核——公开材料未披露接口、授权、载具或数据部署能力，"
                         "不得由品牌名或标准名补推。")
        else:
            lines.extend(layer_lines)
        if opp_gaps:
            checks = []
            for gap in opp_gaps[:5]:
                cards = "、".join(getattr(gap, "suggested_cards", ()) or ())
                checks.append(f"{gap.description}（建议 {cards or '待定卡号'}）")
            lines.append(f"- 待查项：{'；'.join(checks)}")
        else:
            lines.append("- 待查项：无／不适用：本机会暂无开放缺口。")
        lines.append(f"- 责任角色：{_md_plain(owner)}")
        lines.append("")
    return lines


def _render_section_risk(*, conflicts: Sequence[Conflict], claims: Sequence[Claim],
                         scores: Mapping[str, OpportunityScore],
                         claim_map: Mapping[str, Claim], gaps: Sequence[Gap],
                         config: Any) -> list[str]:
    lines: list[str] = []
    compliance_claims = [claim for claim in claims
                         if _track_value(getattr(claim, "dimension", None)) == Dimension.COMPLIANCE.value]
    risk_items: list[tuple[str, str, str, str]] = []
    ban_items: list[str] = []
    for opp_id in sorted(scores):
        score = scores[opp_id]
        for item in getattr(score, "risk", ()) or ():
            code = _risk_code(item) or "—"
            risk_items.append((opp_id, code, _risk_text(item, config), _risk_kind(item, config)))
            if _risk_kind(item, config) == "硬阻断":
                ban_items.append(f"{opp_id}：{_risk_text(item, config)}")
        qualification = dict(getattr(score, "qualification", {}) or {})
        if str(qualification.get("status", "")).lower() == "fail":
            for item in qualification.get("reasons") or ():
                text = _human_text(item)
                risk_items.append((opp_id, "QUAL-FAIL", text, "硬阻断"))
                ban_items.append(f"{opp_id}：{text}")
    if not conflicts and not risk_items and not compliance_claims:
        lines.append(_empty_marker(config, "risk"))
        return lines
    if conflicts:
        lines.append("### 7.1 未解决冲突")
        rows = []
        for conflict in sorted(conflicts, key=lambda c: c.conflict_id):
            claim_ids = [str(cid) for cid in (getattr(conflict, "claim_ids", ()) or ())]
            opposing = []
            for claim_id in claim_ids:
                claim = claim_map.get(claim_id)
                if claim is not None:
                    opposing.append(f"{claim.claim_id}（{claim.document_id}）")
                else:
                    opposing.append(claim_id)
            rows.append((conflict.conflict_id, conflict.judgment_key, "、".join(opposing),
                         conflict.status, conflict.resolution or "待裁决"))
        lines.extend(_table(["冲突 ID", "判断键", "对立证据（文档版本）", "状态", "处理"],
                            rows, unabridged_columns=(2,)))
        lines.append("")
    else:
        lines.append("### 7.1 未解决冲突")
        lines.append(_sub_empty(config, "risk", "无对象级冲突记录"))
        lines.append("")
    lines.append("### 7.2 风险项")
    if risk_items:
        lines.extend(_table(
            ["机会 ID", "风险码", "说明", "类别"],
            [(opp_id, code, text, kind) for opp_id, code, text, kind in risk_items]))
    else:
        lines.append(_sub_empty(config, "risk", "无已核风险项"))
    lines.append("")
    lines.append(f"- 禁项（ban）：{'；'.join(util.distinct_ordered(ban_items)) if ban_items else '无／不适用：本批无已核禁联或硬排除，软风险项按“待核风险”处理。'}")
    lines.append("")
    lines.append("### 7.3 合规、数据安全与复核")
    permissions = dict(_policy(config, "permissions", {}) or {})
    allowed = [key for key, value in sorted(permissions.items()) if value]
    blocked = [key for key, value in sorted(permissions.items()) if not value]
    pii_allowed = list(_policy(config, "pii.allowed", ()) or ())
    prohibited = [str(item) for item in (_policy(config, "prohibited_scopes", ()) or ())]
    lines.append(
        f"- PII 检查：{_md_plain('；'.join(str(item) for item in pii_allowed) or '无／不适用')}；"
        "不保存私人手机号、邮箱或家庭信息（policy 明示）。")
    lines.append(
        f"- 数据边界：允许动作 {_md_plain('、'.join(allowed) or '—')}；"
        f"禁止动作 {_md_plain('、'.join(blocked) or '—')}。")
    if prohibited:
        lines.append(f"- 禁止范围：{_md_plain('；'.join(prohibited))}")
    lines.append("")
    if compliance_claims:
        lines.append("### 7.4 合规维度证据")
        lines.extend(_table(
            ["证据 ID", "机会 ID", "判断键", "状态", "原文摘记"],
            [(claim.claim_id, claim.opportunity_id, claim.judgment_key,
              _enum_cn(claim.status), _md_plain(claim.quote, limit=120))
             for claim in sorted(compliance_claims, key=lambda c: c.claim_id)]))
    lines.append("- 复核人：待指派（合规复核须独立于研究员，假设/待核）。")
    lines.append("- 复核日：随批次复核日统一安排，本批未指定具体日期（假设/待核）。")
    return lines


def _render_section_next(*, gaps: Sequence[Gap], scores: Mapping[str, OpportunityScore],
                         opp_map: Mapping[str, Opportunity], tasks: Sequence[QueryTask],
                         config: Any, track: str = "",
                         claims: Sequence[Claim] = (),
                         documents: Any = None, pilot_plans: Mapping[str, _PilotPlan], cutoff: str | None) -> list[str]:
    lines: list[str] = []
    doc_map = _doc_map(documents)
    claim_list = list(claims)
    closed_rows = [(opp_id, _opportunity_scope(opportunity), _opportunity_project_label(opportunity), action)
                   for opp_id, opportunity in sorted(opp_map.items())
                   if (action := _closed_window_action(opportunity))]
    if closed_rows:
        lines.extend(_table(["机会 ID", "研究范围", "项目/标包", "窗口处置"], closed_rows))
        lines.append("")
    if not gaps:
        lines.append(_empty_marker(config, "next"))
        stop_reasons = sorted({str(task.stop_reason) for task in tasks if task.stop_reason})
        if stop_reasons:
            lines.append(f"- 已记录停止原因：{_md_plain('、'.join(stop_reasons))}")
        if scores and any(not _closed_window_action(opportunity) for opportunity in opp_map.values()):
            lines.append("- 已有评分的对象无开放缺口；如后续补证，按 V2 §5 先查权重最高的缺维。")
        lines.append("")
        lines.extend(_handoff_and_pilot_lines(
            config=config, track=track, claims=claim_list, documents=doc_map,
            claim_map=_claim_map(claim_list), pilot_plans=pilot_plans, cutoff=cutoff))
        return lines
    sorted_gaps = sorted(gaps, key=lambda g: (-float(getattr(g, "priority", 0) or 0), str(g.gap_id)))
    rows = []
    for index, gap in enumerate(sorted_gaps, start=1):
        opportunity = opp_map.get(str(gap.opportunity_id))
        owner = "售前（presales）" if opportunity is not None else "研究员（researcher）"
        rows.append((index, gap.opportunity_id,
                     _gap_dimension_text(config, gap),
                     gap.description, "、".join(getattr(gap, "suggested_cards", ()) or ()) or "—",
                     _next_question(gap), owner, "待定（假设/待核）",
                     _stop_reason_text(getattr(gap, "reason_code", None))))
    lines.extend(_table(
        ["优先序", "机会 ID", "缺失维度", "原因", "建议卡号", "下一问题", "责任角色", "复核日", "停止原因"],
        rows))
    lines.append("")
    if parallel_workflow_enabled(config) and workflow_enabled(config, track):
        lines.append("- 归属、建设意愿及需求预研的补证可并行安排。优先选择预算内预计能取得更多有效证据的任务，"
                     "补到可决定结果或预算耗尽即停止，并保留停止原因。")
    else:
        lines.append("- 补证顺序：先主体/基地与窗口，再处理可跨阈值的关键缺维；"
                     "同权重按 V2 §4 维度表顺序；补到可决定结果或预算耗尽即停止，并保留停止原因。")
    lines.append("")
    lines.extend(_handoff_and_pilot_lines(
        config=config, track=track, claims=claim_list, documents=doc_map,
        claim_map=_claim_map(claim_list), pilot_plans=pilot_plans, cutoff=cutoff))
    return lines


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def _filter_view(*, track: str, entities: Any, opportunities: Any, claims: Any,
                 documents: Any, scores: Any, tasks: Any, observations: Any):
    entity_list = [entity for entity in _as_items(entities)
                   if _track_value(getattr(entity, "track", "")) == track]
    entity_ids = {str(entity.entity_id) for entity in entity_list if getattr(entity, "entity_id", None)}
    opp_list = [opportunity for opportunity in _as_items(opportunities)
                if _track_value(getattr(opportunity, "track", "")) == track
                or str(getattr(opportunity, "entity_id", "")) in entity_ids]
    opp_ids = {str(opportunity.opportunity_id) for opportunity in opp_list
               if getattr(opportunity, "opportunity_id", None)}
    claim_list = [claim for claim in _as_items(claims)
                  if str(getattr(claim, "opportunity_id", "")) in opp_ids]
    doc_ids = {str(getattr(claim, "document_id", "")) for claim in claim_list}
    observation_list = [observation for observation in _as_items(observations)
                        if str(getattr(observation, "opportunity_id", "")) in opp_ids]
    for observation in observation_list:
        for document_id in getattr(observation, "document_ids", ()) or ():
            doc_ids.add(str(document_id))
    doc_list = [document for document in _as_items(documents)
                if str(getattr(document, "document_id", "")) in doc_ids]
    score_map = {key: value for key, value in _score_map(scores).items() if key in opp_ids}
    task_list = [task for task in _as_items(tasks)
                 if str(getattr(task, "opportunity_id", "")) in opp_ids]
    return entity_list, opp_list, claim_list, doc_list, score_map, task_list, observation_list


def _source_status_summary(config: Any, task_list: Sequence[QueryTask],
                          observation_list: Sequence[ToolObservation]) -> tuple[list[str], list[str]]:
    """Classify sources as unavailable vs automatic from actual observations."""
    sources = getattr(config, "sources", {}) or {}
    unavailable: list[str] = []
    automatic: list[str] = []
    routed = {str(source_id) for observation in observation_list
              for source_id in ((getattr(observation, "actual_params", None) or {}).get("discovery_routes") or {})}

    def _is_unavailable(source_id: str) -> bool:
        source = sources.get(source_id)
        return source_id not in routed and str(getattr(source, "connector", "")) == "manual"

    for observation in observation_list:
        per_source = getattr(observation, "per_source", {}) or {}
        for source_id, state in per_source.items():
            if isinstance(state, Mapping):
                status = str(state.get("status", ""))
            else:
                status = str(getattr(state, "status", ""))
            source_id = str(source_id)
            # Classify by connector capability, not by a transient read/domain
            # block.  S29 is an automatic discovery source even when one of its
            # URLs is rejected by the read-domain policy.
            if _is_unavailable(source_id):
                unavailable.append(source_id)
            elif status in ("blocked", "limited", "ok", "empty", "unknown_empty", "partial", "degraded"):
                automatic.append(source_id)
    for task in task_list:
        if str(getattr(task, "stop_reason", "") or "") in ("MANUAL_ONLY", "SEARCH_NOT_SUPPORTED"):
            for source_id in getattr(task, "sources", ()) or ():
                source_id = str(source_id)
                (unavailable if _is_unavailable(source_id) else automatic).append(source_id)
    return list(dict.fromkeys(unavailable)), list(dict.fromkeys(automatic))


def _source_label(config: Any, source_id: str) -> str:
    source = (getattr(config, "sources", {}) or {}).get(source_id)
    return f"{source_id}（{getattr(source, 'name', '')}）" if source is not None else source_id


def _source_status_lines(config: Any, task_list: Sequence[QueryTask],
                         observation_list: Sequence[ToolObservation]) -> list[str]:
    unavailable, automatic = _source_status_summary(config, task_list, observation_list)
    lines: list[str] = []
    if unavailable:
        lines.append("- **未自动取得来源**：" + "、".join(
            _source_label(config, source) for source in unavailable[:8])
            + "；本批无可用自动通道或凭据，已记为缺口，不得补推。")
    else:
        lines.append("- **未自动取得来源**：无。")
    if automatic:
        lines.append("- **自动来源**：" + "、".join(
            _source_label(config, source) for source in automatic[:8]) + "。")
    return lines


_OPPORTUNITY_OVERVIEW_HEADERS = (
    "机会 ID", "对象", "执行单元", "研究范围", "项目/标包", "窗口", "档位", "总分/区间",
    "覆盖率", "已核事实", "关键缺口", "下一步",
)


def _opportunity_overview_rows(
    opportunities: Mapping[str, Opportunity], entities: Mapping[str, Entity],
    scores: Mapping[str, OpportunityScore], accepted: Sequence[Claim], config: Any,
) -> list[tuple[Any, ...]]:
    rows = []
    for opp_id, opportunity in sorted(opportunities.items()):
        entity = entities.get(str(opportunity.entity_id))
        score = scores.get(opp_id)
        claim_count = sum(1 for claim in accepted if str(claim.opportunity_id) == opp_id)
        closed_action = _closed_window_action(opportunity)
        if score is None:
            tier, score_text, coverage = "未评分", "—", "—"
        else:
            tier = _enum_cn(score.tier, "未评分")
            if score.s is not None:
                score_text = _fmt_num(score.s)
            else:
                score_text = "无正式分" if closed_action else f"{_fmt_num(score.l)}–{_fmt_num(score.u)}"
            coverage = f"{float(score.coverage or 0):.0%}"
        missing = "—" if closed_action else "、".join(_missing_dimension_names(score, config)[:3]) or "—"
        next_action = closed_action or (
            "按第 4/8 节核对证据与触达前准备" if claim_count
            else "证据不足，先补来源或换检索模板重试")
        rows.append((opp_id, entity.canonical_name if entity else "—", opportunity.execution_unit,
                     _opportunity_scope(opportunity), _opportunity_project_label(opportunity),
                     _enum_cn(opportunity.window_status), tier, score_text, coverage,
                     claim_count, missing, next_action))
    return rows


def _render_executive_summary(*, run: Any, config: Any, entity_map: Mapping[str, Entity],
                              opp_map: Mapping[str, Opportunity],
                              score_map: Mapping[str, OpportunityScore],
                              claim_list: Sequence[Claim],
                              gap_list: Sequence[Gap],
                              task_list: Sequence[QueryTask],
                              observation_list: Sequence[ToolObservation],
                              doc_map: Mapping[str, Any], track: str) -> list[str]:
    """One-page, decision-first view placed before the eight audit sections."""
    accepted = _accepted_claims(claim_list)
    tier_counts: dict[str, int] = {}
    for score in score_map.values():
        key = _enum_cn(getattr(score, "tier", None), "未评分")
        tier_counts[key] = tier_counts.get(key, 0) + 1
    scored = len(score_map)
    formal = sum(1 for score in score_map.values()
                 if getattr(score, "s", None) is not None)
    lines = ["## 0. 执行摘要（先看这一页）", ""]
    conclusion = (
        f"**一眼结论**：本轨登记 **{len(opp_map)}** 个机会，已评分 **{scored}** 个，"
        f"其中 **{formal}** 个形成正式分；已核事实 **{len(accepted)}** 条，"
        f"读到原件 **{len(doc_map)}** 份。")
    lines.append(conclusion)
    lines.append("")
    if not opp_map:
        lines.append("无／不适用：本轨没有进入研究的机会。")
        lines.append("")
        return lines

    lines.append("### 机会速览")
    lines.extend(_table(_OPPORTUNITY_OVERVIEW_HEADERS,
                        _opportunity_overview_rows(opp_map, entity_map, score_map, accepted, config)))
    lines.append("")

    lines.append("### 来源与阻塞")
    lines.extend(_source_status_lines(config, task_list, observation_list))
    lines.append("")
    lines.append("**建议阅读顺序**：本节 → 第 4 节（评分）→ 第 3.4 节（证据台账）→ 第 8 节（补证/下一步）；"
                 "第 3.1–3.3 节是审计明细，可最后看。")
    lines.append("")
    return lines


def render_track_report(*, run: Any, receipt: dict, entities: Any, opportunities: Any,
                        claims: Any, documents: Any, scores: Any, gaps: Any,
                        conflicts: Any, observations: Any, tasks: Any,
                        config: Any, track: str, generated_at: str, strict: bool = True) -> str:
    """Render the strict eight-section Chinese Markdown report for one track.

    Raises :class:`ContractError` when :func:`traceability_check` finds a score or
    conclusion that cannot be traced back to a claim + document version.
    """
    track_value = _track_value(track)
    if track_value not in ("academic", "industry"):
        raise ConfigError(f"未知路径：{track_value!r}")
    _sections(config)  # fail fast on a broken report_map

    if strict:
        problems = traceability_check(scores=scores, claims=claims, documents=documents,
                                      config=config)
        if problems:
            raise ContractError("报告可追溯性检查失败：" + "；".join(problems))

    (entity_list, opp_list, claim_list, doc_list, score_map,
     task_list, observation_list) = _filter_view(
        track=track_value, entities=entities, opportunities=opportunities, claims=claims,
        documents=documents, scores=scores, tasks=tasks, observations=observations)

    entity_map = _entity_map(entity_list)
    opp_map = {str(opportunity.opportunity_id): opportunity for opportunity in opp_list}
    claims_by_opp: dict[str, list[Claim]] = {}
    for claim in claim_list:
        claims_by_opp.setdefault(claim.opportunity_id, []).append(claim)
    if workflow_enabled(config, track_value):
        pilot_plans = {opp_id: workflow.pilot for opp_id, score in score_map.items()
                       if (workflow := getattr(score, "business_workflow", None)) is not None
                       and workflow.need.status == "passed" and workflow.pilot is not None}
    else:
        pilot_plans = {opp_id: _pilot_plan(opportunity, claims_by_opp.get(opp_id, ()), score_map.get(opp_id))
                       for opp_id, opportunity in opp_map.items()}
    claim_map = _claim_map(claim_list)
    doc_map = _doc_map(doc_list)
    gap_list = _active_gaps([gap for gap in _as_items(gaps)
                             if str(getattr(gap, "opportunity_id", "")) in opp_map], opp_map)
    conflict_list = [conflict for conflict in _as_items(conflicts)
                     if str(getattr(conflict, "opportunity_id", "")) in opp_map]
    track_receipt = _receipt_for_track(receipt, track_value)

    sections = {section["id"]: section for section in _sections(config)}
    lines: list[str] = []
    lines.extend(_render_header(run=run, config=config, track=track_value,
                                generated_at=generated_at))
    lines.extend(_render_executive_summary(
        run=run, config=config, entity_map=entity_map, opp_map=opp_map,
        score_map=score_map, claim_list=claim_list, gap_list=gap_list,
        task_list=task_list, observation_list=observation_list,
        doc_map=doc_map, track=track_value))
    lines.append("---")
    lines.append("")
    ordered = [sections[key] for key in
               ("intake", "profile", "research", "scoring", "tiers", "matching", "risk", "next")]

    body_builders = {
        "intake": lambda: _render_section_intake(run=run, receipt=track_receipt,
                                                 config=config),
        "profile": lambda: _render_section_profile(
            entities=entity_list, opportunities=opp_list, score_map=score_map,
            receipt=track_receipt, config=config)
        + business_workflow_lines(opp_map, score_map, claim_map, config),
        "research": lambda: _render_section_research(
            tasks=task_list, observations=observation_list, claims=claim_list,
            doc_map=doc_map, claim_map=claim_map, config=config, track=track_value,
            cutoff=getattr(run, "cutoff_date", None)),
        "scoring": lambda: _render_section_scoring(
            scores=score_map, entities=entity_map, opp_map=opp_map,
            claim_map=claim_map, config=config, track=track_value),
        "tiers": lambda: _render_section_tiers(
            scores=score_map, entities=entity_map, opp_map=opp_map,
            claim_map=claim_map, config=config, cutoff=getattr(run, "cutoff_date", None)),
        "matching": lambda: _render_section_matching(
            claims=claim_list, scores=score_map, entities=entity_map, opp_map=opp_map,
            claim_map=claim_map, gaps=gap_list, config=config, track=track_value, pilot_plans=pilot_plans),
        "risk": lambda: _render_section_risk(
            conflicts=conflict_list, claims=claim_list, scores=score_map,
            claim_map=claim_map, gaps=gap_list, config=config),
        "next": lambda: _render_section_next(
            gaps=gap_list, scores=score_map, opp_map=opp_map,
            tasks=task_list, config=config, track=track_value,
            claims=claim_list, documents=doc_map, pilot_plans=pilot_plans,
            cutoff=getattr(run, "cutoff_date", None)),
    }

    for section in ordered:
        section_id = str(section["id"])
        lines.append(f"## {int(section['no'])}. {section['title']}")
        lines.append("")
        lines.extend(body_builders[section_id]())
        lines.append("")

    lines.append("---")
    lines.append(
        f"> 说明：本报告由批次 {_md_plain(getattr(run, 'run_id', '—'))} 的冻结视图确定性生成；"
        "结论与分数均绑定 claim_id/document_id；推断均标注“假设/待核”；不含模型逐步推理。")
    lines.append("")
    return "\n".join(lines)


def render_summary(*, run: Any, receipt: Any, scores: Any, config: Any,
                   views: Mapping[str, Any] | None = None) -> str:
    """Render the cross-track batch summary (Markdown, Chinese, deterministic)."""
    reports: list[Mapping[str, Any]] = []
    if isinstance(receipt, Mapping) and receipt.get("track"):
        reports = [receipt]
    elif isinstance(receipt, Mapping) and isinstance(receipt.get("receipts"), Mapping):
        reports = [receipt["receipts"][key] for key in sorted(receipt["receipts"], key=str)]
    elif isinstance(receipt, Mapping):
        reports = [receipt]
    score_map = _score_map(scores)
    lines: list[str] = [
        "# 材料领域潜在商业客户：批次摘要",
        "",
        f"- 批次 run_id：{_md_plain(getattr(run, 'run_id', '—'))}",
        f"- 研究截止日：{_md_plain(getattr(run, 'cutoff_date', '—'))}"
        f"（时区 {_md_plain(getattr(run, 'cutoff_tz', '—'))}）",
        f"- 规则摘要：{_md_plain(getattr(run, 'config_digest', '') or getattr(config, 'digest', '') or '—')}",
        "",
    ]
    if views:
        entity_list = _as_items(views.get("entities") or ())
        opp_list = _as_items(views.get("opportunities") or ())
        claim_list = _as_items(views.get("claims") or ())
        task_list = _as_items(views.get("tasks") or ())
        observation_list = _as_items(views.get("observations") or ())
        doc_map = _doc_map(_as_items(views.get("documents") or ()))
        entity_map = _entity_map(entity_list)
        opp_map = {str(o.opportunity_id): o for o in opp_list}
        accepted = _accepted_claims(claim_list)
        lines.append("## 0. 一眼结论（先看这一页）")
        lines.append("")
        lines.append(
            f"- 机会 **{len(opp_map)}** 个；已核事实 **{len(accepted)}** 条；"
            f"读到原件 **{len(doc_map)}** 份；下面按对象给出结论与下一步。")
        retries = sum(task.query_version > 1 for task in task_list)
        lines.append(f"- **卡片重试**：重试任务 {retries} 个。")
        lines.append("")
        rows = _opportunity_overview_rows(opp_map, entity_map, score_map, accepted, config)
        if rows:
            lines.append("### 机会速览")
            lines.extend(_table(_OPPORTUNITY_OVERVIEW_HEADERS, rows))
        else:
            lines.append(f"{_threshold(config, 'report.empty_marker', '无／不适用')}：本批没有进入研究的机会。")
        lines.append("")
        lines.append("### 来源与阻塞")
        lines.extend(_source_status_lines(config, task_list, observation_list))
        lines.append("")
        lines.append("### 阅读顺序")
        lines.append("0 本节 → 2 分档 → 3 优先名单 → 各轨八节报告（先看第 0/4/8 节）。")
        lines.append("")
    if not reports:
        lines.append(
            f"{_threshold(config, 'report.empty_marker', '无／不适用')}：本批未提供回执，无法汇总。")
        return "\n".join(lines)
    rows = []
    for item in reports:
        track = str(item.get("track", ""))
        rows.append((
            _track_title(config, track) if track else "—",
            item.get("raw_rows", "—"), item.get("valid_entities", "—"),
            item.get("sampled_entities", "—"), item.get("not_sampled_rows", "—"),
            item.get("duplicate_rows", "—"), item.get("clarify_rows", "—"),
            item.get("unsupported_rows", "—"),
            "通过" if item.get("closure_ok") else "未通过",
        ))
    lines.append("## 1. 受理与抽样")
    lines.extend(_table(
        ["路径", "原始行", "有效对象", "抽中", "未抽中", "重复", "待澄清", "暂不支持", "回执闭合"],
        rows))
    lines.append("")
    lines.append("## 2. 分档结果")
    summary_rows = []
    for track in ("academic", "industry"):
        track_scores = [score for score in score_map.values() if _track_value(score.track) == track]
        tiers = [_track_value(score.tier) for score in track_scores]
        priority, verify, excluded = (tiers.count(tier.value)
                                      for tier in (Tier.PRIORITY, Tier.VERIFY, Tier.EXCLUDED))
        summary_rows.append((_track_title(config, track), len(track_scores), priority, verify, excluded,
                             len(track_scores) - priority - verify - excluded,
                             sum(score.s is None for score in track_scores)))
    lines.extend(_table(
        ["路径", "已评分机会", "优先名单", "待验证名单", "排除/不建议", "未分档", "其中未形成正式分"],
        summary_rows))
    lines.append("- 分档和未分档合计为已评分机会数。未形成正式分是其中的数量，独立于窗口排除和待验证结论。")
    lines.append("")
    lines.append("## 3. 优先名单预览")
    preview_rows = []
    for score in _tiered_scores(score_map):
        if _track_value(getattr(score, "tier", None)) != Tier.PRIORITY.value or score.s is None:
            continue
        preview_rows.append((_enum_cn(score.tier), score.rank if score.rank is not None else "—",
                             score.opportunity_id, _fmt_num(score.s),
                             _enum_cn(getattr(score, "confidence", None))))
    if preview_rows:
        lines.extend(_table(["档位", "名次", "机会 ID", "总分", "置信"], preview_rows))
    else:
        lines.append(f"{_threshold(config, 'report.empty_marker', '无／不适用')}："
                     "本批没有通过 70 分且置信高/中、资格成立的优先机会。")
    lines.append("")
    lines.append("## 4. 说明")
    lines.append("- 分轨细节见各轨八节报告；未抽中对象记为“未评估”，不进入评分与名单。")
    lines.append("- 本摘要由冻结视图确定性生成，不包含模型逐步推理；推断标注“假设/待核”。")
    lines.append("")
    return "\n".join(lines)

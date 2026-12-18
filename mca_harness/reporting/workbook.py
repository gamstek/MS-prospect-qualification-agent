"""Workbook / CSV export of the frozen batch view.

Implements ``docs/CONTRACTS.md`` §6.3. The sheet layout comes from
``config/report_map.v1.json`` → ``workbook.sheets``. A historical layout may
list retired columns, which are omitted when it is rendered again. A supplied
review queue with leads adds one filterable sheet after the configured sheets.

Guarantees:

* numbers stay numeric (锚点/权重/总分/名次 …), dates are ``YYYY-MM-DD`` text,
  empty values stay empty;
* no cell is ever written as a formula — text beginning with ``=`` is escaped so
  external page content cannot be executed when the workbook is opened;
* when ``openpyxl`` is unavailable, :func:`export_workbook` falls back to a CSV
  directory (one file per sheet) and returns that directory path.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import util
from ..decision.tiers import representative_scores
from ..decision.workflow import workflow_enabled
from ..domain import (
    DIMENSIONS,
    Dimension,
    Track,
)
from ..errors import ConfigError
from .information_types import InformationProfile
from .presales import COMPLIANCE_LABELS, PresalesAssessment
from .report import (
    _active_gaps,
    _closed_window_action,
    _next_question,
    _pilot_plan,
    _risk_text,
    business_workflow_wait_reason,
)
from .review_queue import ReviewSources, level_label, review_id, review_text, scoring_status

__all__ = ["export_csv_dir", "export_workbook"]

_ILLEGAL_CHARS = re.compile(r"[\000-\010]|[\013-\014]|[\016-\037]")
_TIER_ORDER = {"priority": 0, "verify": 1, "excluded": 2}
_FORMULA_PREFIXES = ("=",)
_REVIEW_FORMULA_PREFIXES = ("=", "+", "-", "@", "＝", "＋", "－", "＠")
_REVIEW_COLUMNS = (
    "对象", "机会编号", "执行单位", "范围", "计分状态", "维度", "信息证据等级", "来源类型",
    "标题", "日期", "位置", "摘录", "疑点", "下一步", "来源链接", "文档编号", "事实编号",
    "观察编号", "本机会信息覆盖维数", "本机会信息加权覆盖率（%）", "冻结业务成熟度",
    "线索预估档位（待核）", "预估依据",
)
_PRESALES_COLUMNS = (
    "轨道", "机会编号", "对象", "执行单位", "父机会编号", "代表机会", "销售行动", "处置原因",
    "本轨研究次序", "下一问题", "下份原件", "参考外查次数", "采购窗口", "记录截止", "截止时区",
    "执行归属", "合规", "区间支持业务档", "已核总分", "已核下限", "已核上限",
    "可评部分匹配度（满分100）", "已核权重（%）", "含预估权重（%）", "信息覆盖（%）",
    "分维已核值及来源", "分维待核预估及来源", "未决冲突", "高于已核值的待核线索",
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _as_items(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value[key] for key in sorted(value, key=str)]
    if isinstance(value, (str, bytes)):
        return []
    return list(value)


def _track_value(value: Any) -> str:
    if isinstance(value, Track):
        return value.value
    text = getattr(value, "value", None)
    return str(text if text is not None else value)


def _enum_cn(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value_cn", value))


def _track_cn(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value_cn", value))


def _join(items: Iterable[Any]) -> str:
    return "、".join(str(item) for item in items if item not in (None, ""))


def _num(value: Any) -> Any:
    """Keep numbers numeric; return ``None`` for empty values."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    try:
        text = str(value).strip().replace(",", "")
        if not text:
            return None
        number = float(text)
        return int(number) if number.is_integer() else number
    except (TypeError, ValueError):
        return None


def _safe_text(value: Any) -> Any:
    """Make a cell safe: strings are trimmed, control chars removed, “=” escaped."""
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    text = _ILLEGAL_CHARS.sub("", value)
    if not text:
        return None
    if text.startswith(_FORMULA_PREFIXES):
        # Excel would execute “=...” as a formula; store it as literal text.
        text = "'" + text
    return text


def _score_map(scores: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(scores, Mapping):
        for key in sorted(scores, key=str):
            score = scores[key]
            out[str(getattr(score, "opportunity_id", "") or key)] = score
    else:
        for item in _as_items(scores):
            opportunity_id = str(getattr(item, "opportunity_id", "") or "")
            if opportunity_id:
                out[opportunity_id] = item
    return out


def _score_dimensions(score: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, dim_score in dict(getattr(score, "dimensions", {}) or {}).items():
        dimension = getattr(dim_score, "dimension", None)
        name = _track_value(dimension) if dimension is not None else str(key)
        out[str(name)] = dim_score
    return out


def _weights(config: Any, track: str) -> dict[str, int]:
    rubric = getattr(config, "rubric", None)
    weights = getattr(rubric, "weights", None)
    if not isinstance(weights, Mapping):
        return {}
    table = weights.get(track) or {}
    out: dict[str, int] = {}
    for key, value in dict(table).items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):  # pragma: no cover - validated config
            pass
    return out


def _dimension_cn(config: Any, dimension: str) -> str:
    rubric = getattr(config, "rubric", None)
    dimensions = getattr(rubric, "dimensions", None)
    if isinstance(dimensions, Mapping):
        entry = dimensions.get(dimension)
        if isinstance(entry, Mapping) and entry.get("label_cn"):
            return str(entry["label_cn"])
    try:
        return Dimension(dimension).value_cn
    except ValueError:  # pragma: no cover - dimension list is closed
        return dimension


def _iso(value: Any) -> str | None:
    return util.iso_date(value) if value not in (None, "") else None


def _sheet_specs(
    config: Any, *, review: bool = False, presales: bool = False
) -> list[Mapping[str, Any]]:
    report_map = getattr(config, "report_map", None)
    if not isinstance(report_map, Mapping):
        raise ConfigError("config.report_map 缺失或类型不正确")
    workbook = report_map.get("workbook")
    if not isinstance(workbook, Mapping):
        raise ConfigError("config.report_map.workbook 缺失")
    sheets = list(workbook.get("sheets") or [])
    if not sheets:
        raise ConfigError("config.report_map.workbook.sheets 为空")
    for sheet in sheets:
        if not sheet.get("name") or not sheet.get("source") or not sheet.get("columns"):
            raise ConfigError(f"report_map.workbook.sheets 条目不完整：{sheet!r}")
    if review:
        sheets.append({"name": "人工复核", "source": "review", "columns": _REVIEW_COLUMNS})
    if presales:
        sheets.append(
            {"name": "售前初评与行动", "source": "presales", "columns": _PRESALES_COLUMNS}
        )
    # Retrying a report may load a frozen layout from before these columns were retired.
    retired_columns = {"置信", "置信度", "维度置信"}
    return [{**sheet, "columns": [column for column in sheet["columns"] if column not in retired_columns]}
            for sheet in sheets]


# --------------------------------------------------------------------------- #
# row builders (one per workbook sheet source)
# --------------------------------------------------------------------------- #
def _rows_receipt(receipt: Any, run: Any) -> list[list[Any]]:
    if not isinstance(receipt, Mapping) or not receipt:
        return []
    payloads: list[Mapping[str, Any]] = []
    nested = receipt.get("receipts")
    if isinstance(nested, Mapping):
        payloads = [nested[key] for key in sorted(nested, key=str)
                    if isinstance(nested[key], Mapping)]
    else:
        payloads = [receipt]
    rows: list[list[Any]] = []
    for item in payloads:
        track = str(item.get("track", "") or "")
        track_cn = {"academic": "学术", "industry": "产业"}.get(track, track)
        input_ref = item.get("input_path") or item.get("input_kind") or track_cn
        rows.append([
            getattr(run, "run_id", "") or item.get("run_id", ""),
            _iso(getattr(run, "cutoff_date", None) or item.get("cutoff_date")),
            getattr(run, "cutoff_tz", "") or item.get("cutoff_tz", ""),
            input_ref,
            _num(item.get("raw_rows")),
            _num(item.get("valid_entities")),
            _num(item.get("duplicate_rows")),
            _num(item.get("clarify_rows")),
            _num(item.get("unsupported_rows")),
            _num(item.get("not_sampled_rows")),
            _num(item.get("opportunity_splits")),
        ])
    return rows


def _entity_index(entities: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for entity in _as_items(entities):
        entity_id = getattr(entity, "entity_id", None)
        if entity_id:
            out[str(entity_id)] = entity
    return out


def _rows_entities_opportunities(entities: Any, opportunities: Any) -> list[list[Any]]:
    entity_map = _entity_index(entities)
    rows = []
    for opportunity in sorted(_as_items(opportunities),
                              key=lambda o: str(getattr(o, "opportunity_id", ""))):
        entity = entity_map.get(str(getattr(opportunity, "entity_id", "")))
        rows.append([
            str(getattr(entity, "entity_id", "") or getattr(opportunity, "entity_id", "")),
            _track_cn(getattr(opportunity, "track", None)),
            str(getattr(entity, "canonical_name", "") or ""),
            _join(getattr(entity, "aliases", ()) or ()),
            str(getattr(entity, "primary_unit", "") or getattr(entity, "group_name", "") or ""),
            str(getattr(opportunity, "execution_unit", "") or ""),
            str(getattr(opportunity, "experiment_stage", "") or ""),
            str(getattr(opportunity, "opportunity_id", "") or ""),
            str(getattr(opportunity, "opportunity_type", "") or ""),
            str(getattr(opportunity, "buyer", "") or ""),
            str(getattr(opportunity, "project_ref", "") or ""),
            _enum_cn(getattr(opportunity, "research_status", None)),
            _enum_cn(getattr(opportunity, "window_status", None)),
        ])
    return rows


def _rows_claims_documents(claims: Any, documents: Any) -> list[list[Any]]:
    document_map: dict[str, Any] = {}
    for document in _as_items(documents):
        document_id = getattr(document, "document_id", None)
        if document_id:
            document_map[str(document_id)] = document
    rows = []
    for claim in sorted(_as_items(claims),
                        key=lambda c: (str(getattr(c, "opportunity_id", "")),
                                       str(getattr(c, "claim_id", "")))):
        document = document_map.get(str(getattr(claim, "document_id", "")))
        rows.append([
            str(getattr(claim, "claim_id", "") or ""),
            str(getattr(claim, "opportunity_id", "") or ""),
            str(getattr(claim, "judgment_key", "") or ""),
            _enum_cn(getattr(claim, "dimension", None)),
            str(getattr(claim, "fact", "") or ""),
            str(getattr(claim, "quote", "") or ""),
            str(getattr(claim, "locator", "") or ""),
            str(getattr(claim, "document_id", "") or ""),
            str(getattr(document, "url", "") or "") if document is not None else "",
            _iso(getattr(document, "publish_date", None)) if document is not None else None,
            _enum_cn(getattr(document, "access_level", None)) if document is not None else "",
            _enum_cn(getattr(claim, "support", None)),
            _enum_cn(getattr(claim, "status", None)),
            str(getattr(claim, "reason_code", "") or ""),
            str(getattr(claim, "applicable_unit", "") or ""),
            _enum_cn(getattr(document, "doc_type", None)) if document is not None else "",
            str(getattr(document, "publisher", "") or "") if document is not None else "",
            _iso(getattr(document, "event_date", None)) if document is not None else None,
        ])
    return rows


def _rows_tasks_observations(tasks: Any, observations: Any) -> list[list[Any]]:
    observation_by_task: dict[str, Any] = {}
    for observation in _as_items(observations):
        task_id = str(getattr(observation, "task_id", "") or "")
        observation_by_task.setdefault(task_id, observation)
    rows = []
    for task in sorted(_as_items(tasks),
                       key=lambda t: (str(getattr(t, "opportunity_id", "")),
                                      str(getattr(t, "task_id", "")))):
        observation = observation_by_task.get(str(getattr(task, "task_id", "")))
        per_source: dict[str, Any] = {}
        if observation is not None:
            per_source = dict(getattr(observation, "per_source", {}) or {})
        per_source_text = ";".join(
            f"{source_id}:{getattr(per_source[source_id], 'value', per_source[source_id])}"
            for source_id in sorted(per_source, key=str))
        rows.append([
            str(getattr(task, "task_id", "") or ""),
            str(getattr(task, "opportunity_id", "") or ""),
            str(getattr(task, "card_id", "") or ""),
            str(getattr(task, "target_gap", "") or ""),
            str(getattr(task, "tool", "") or ""),
            _join(getattr(task, "sources", ()) or ()),
            _enum_cn(getattr(observation, "status", None)) if observation is not None else "",
            per_source_text,
            _num(len(getattr(observation, "items", ()) or ())) if observation is not None else None,
            _num(getattr(observation, "request_count", None)) if observation is not None else None,
            _num(getattr(observation, "latency_ms", None)) if observation is not None else None,
            str(getattr(observation, "stop_reason", "") or "") if observation is not None else "",
        ])
    return rows


def _device_gate(config: Any, score: Any, claim_map: Mapping[str, Any]) -> str:
    dimensions = _score_dimensions(score)
    integration = dimensions.get(Dimension.INTEGRATION.value)
    if integration is None or getattr(integration, "anchor", None) is None:
        return "不适用（集成维度缺证）"
    anchor = int(integration.anchor)
    if anchor <= 3:
        return "不适用（≤3 分无需设备表）"
    device_table = getattr(config, "device_table", None)
    if device_table is None:
        return "不通过（缺设备表版本）"
    bound = 0
    for claim_id in getattr(integration, "claim_ids", ()) or ():
        claim = claim_map.get(str(claim_id))
        if claim is not None and getattr(claim, "device_row", None):
            bound += 1
    if not bound:
        return "不通过（未绑定设备表行号）"
    return "通过（设备表版本+行号）" if anchor <= 4 else "待核（5 分需联合验证）"


def _rows_scores(scores: Any, config: Any, claims: Any = None) -> list[list[Any]]:
    claim_map: dict[str, Any] = {}
    for claim in _as_items(claims):
        claim_id = getattr(claim, "claim_id", None)
        if claim_id:
            claim_map[str(claim_id)] = claim
    rows: list[list[Any]] = []
    score_map = _score_map(scores)
    for opp_id in sorted(score_map):
        score = score_map[opp_id]
        track_value = _track_value(getattr(score, "track", None))
        weights = _weights(config, track_value)
        dimensions = _score_dimensions(score)
        gate = _device_gate(config, score, claim_map)
        for dimension in DIMENSIONS:
            dim_score = dimensions.get(dimension.value)
            anchor = getattr(dim_score, "anchor", None) if dim_score is not None else None
            weight = weights.get(dimension.value)
            contribution = (weight * int(anchor) / 5) if (weight is not None and anchor is not None) else None
            claim_ids = [str(cid) for cid in (getattr(dim_score, "claim_ids", ()) or ())] if dim_score is not None else []
            rows.append([
                opp_id,
                _track_cn(getattr(score, "track", None)),
                _dimension_cn(config, dimension.value),
                _num(anchor),
                _num(weight),
                _num(contribution),
                ",".join(claim_ids),
                _num(getattr(score, "s", None)),
                _num(getattr(score, "l", None)),
                _num(getattr(score, "u", None)),
                _num(getattr(score, "coverage", None)),
                gate,
            ])
    return rows


def _claims_by_opportunity(claims: Any) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for claim in _as_items(claims):
        opportunity_id = str(getattr(claim, "opportunity_id", "") or "")
        if opportunity_id:
            out.setdefault(opportunity_id, []).append(claim)
    for items in out.values():
        items.sort(key=lambda claim: str(getattr(claim, "claim_id", "")))
    return out


def _gaps_by_opportunity(gaps: Any) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for gap in _as_items(gaps):
        opportunity_id = str(getattr(gap, "opportunity_id", "") or "")
        if opportunity_id:
            out.setdefault(opportunity_id, []).append(gap)
    for items in out.values():
        items.sort(key=lambda gap: (-float(getattr(gap, "priority", 0) or 0),
                                    str(getattr(gap, "gap_id", ""))))
    return out


def _pain_summary(score: Any, opportunity_claims: Sequence[Any]) -> str:
    dimensions = _score_dimensions(score)
    pain = dimensions.get(Dimension.PAIN.value)
    anchor = getattr(pain, "anchor", None) if pain is not None else None
    if anchor is not None:
        return f"痛点锚点 {int(anchor)}"
    for claim in opportunity_claims:
        if _enum_cn(getattr(claim, "dimension", None)) != Dimension.PAIN.value_cn:
            continue
        fact = str(getattr(claim, "fact", "") or "")
        if fact:
            return fact
    return ""


def _rows_tiered(scores: Any, entities: Any, opportunities: Any,
                 config: Any, claims: Any = None, gaps: Any = None) -> list[list[Any]]:
    entity_map = _entity_index(entities)
    opp_map = {str(getattr(opportunity, "opportunity_id", "")): opportunity
               for opportunity in _as_items(opportunities)}
    score_map = _score_map(scores)
    claim_index = _claims_by_opportunity(claims)
    gap_index = _gaps_by_opportunity(gaps)
    representatives = representative_scores(score_map, opportunities)

    def sort_key(score: Any) -> tuple:
        tier = _track_value(getattr(score, "tier", None)) if getattr(score, "tier", None) is not None else ""
        primary = getattr(score, "s", None)
        if primary is None:
            primary = getattr(score, "u", None)
        return (_TIER_ORDER.get(tier, 9),
                getattr(score, "rank", None) if getattr(score, "rank", None) is not None else 10 ** 6,
                -float(primary if primary is not None else -1),
                str(getattr(score, "opportunity_id", "")))

    rows = []
    for score in sorted(score_map.values(), key=sort_key):
        opp_id = str(getattr(score, "opportunity_id", ""))
        opportunity = opp_map.get(opp_id)
        entity = entity_map.get(str(getattr(opportunity, "entity_id", ""))) if opportunity is not None else None
        total = getattr(score, "s", None)
        closed_action = _closed_window_action(opportunity)
        total_text = (total if total is not None else "无正式分" if closed_action
                      else f"{getattr(score, 'l', '')}–{getattr(score, 'u', '')}")
        qualification = dict(getattr(score, "qualification", {}) or {})
        status = str(qualification.get("status", "") or "")
        qualification_text = {"pass": "通过", "fail": "不通过", "pending": "待核"}.get(status, status)
        risk_items = list(getattr(score, "risk", ()) or ())
        risk = "；".join(_risk_text(item, config) for item in risk_items) if risk_items else ""
        ordering = getattr(score, "ordering", {}) or {}
        ordering_text = (json.dumps(ordering, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), default=str) if ordering else "")
        opportunity_claims = claim_index.get(opp_id, [])
        opportunity_gaps = gap_index.get(opp_id, [])
        entity_id = str(getattr(opportunity, "entity_id", "") or "") if opportunity is not None else ""
        if entity_id:
            representative = "是" if representatives.get(entity_id) == opp_id else "否"
        else:
            representative = "待核"
        if workflow_enabled(config, _track_value(getattr(score, "track", None))):
            workflow = getattr(score, "business_workflow", None)
            pilot = workflow.pilot if workflow is not None and workflow.need.status == "passed" and not closed_action else None
            stopped = workflow is not None and workflow.stopped
            label = "需求判断已停止" if stopped else "需求方案待放行"
            plan_text = closed_action or f"{label}。{business_workflow_wait_reason(score)}。"
        else:
            pilot = _pilot_plan(opportunity, opportunity_claims, score) if opportunity is not None else None
            plan_text = ""
        if pilot is not None:
            plan_text = f"{pilot.stage}｜{pilot.action}（内部研判，现场另行授权）"
        rows.append([
            _track_cn(getattr(score, "track", None)),
            _enum_cn(getattr(score, "tier", None)),
            _num(getattr(score, "rank", None)),
            str(getattr(entity, "canonical_name", "") or ""),
            str(getattr(opportunity, "execution_unit", "") or "") if opportunity is not None else "",
            opp_id,
            total_text,
            _enum_cn(getattr(opportunity, "window_status", None)) if opportunity is not None else "",
            qualification_text,
            risk,
            ordering_text,
            # ---- 业务设计 §5 business columns (appended, original order kept) ---- #
            str(getattr(opportunity, "buyer", "") or "") if opportunity is not None else "",
            _pain_summary(score, opportunity_claims),
            plan_text,
            representative,
            closed_action or (_next_question(opportunity_gaps[0]) if opportunity_gaps else ""),
            "售前（presales）" if opportunity_gaps and not closed_action else "",
            "",
        ])
    return rows


def _rows_gaps(gaps: Any) -> list[list[Any]]:
    sorted_gaps = sorted(_as_items(gaps),
                         key=lambda gap: (-float(getattr(gap, "priority", 0) or 0),
                                          str(getattr(gap, "gap_id", ""))))
    rows = []
    for index, gap in enumerate(sorted_gaps, start=1):
        dimension = getattr(gap, "dimension", None)
        dimension_text = ""
        if dimension is not None:
            try:
                dimension_text = Dimension(_track_value(dimension)).value_cn
            except ValueError:  # pragma: no cover - closed enum
                dimension_text = _track_value(dimension)
        rows.append([
            index,
            str(getattr(gap, "opportunity_id", "") or ""),
            dimension_text,
            str(getattr(gap, "description", "") or ""),
            _join(getattr(gap, "suggested_cards", ()) or ()),
            str(getattr(gap, "judgment_key", "") or ""),
            "售前（presales）",
            "待定",
            str(getattr(gap, "reason_code", "") or ""),
        ])
    return rows


def _review_rows(
    profiles: Mapping[str, InformationProfile],
    entities: Any,
    opportunities: Any,
    scores: Any,
    documents: Any,
    observations: Any,
) -> list[list[Any]]:
    """Export every lead, retaining the opportunity and scope for filtering."""
    sources = ReviewSources(_as_items(documents), _as_items(observations))
    entity_map = _entity_index(entities)
    score_map = _score_map(scores)
    rows = []
    for opp in _as_items(opportunities):
        key = opp.opportunity_id
        profile = profiles.get(key)
        if not isinstance(profile, InformationProfile) or profile.opportunity_id != key:
            continue
        entity = entity_map.get(opp.entity_id)
        for lead in profile.leads:
            estimate = profile.estimate_for(lead)
            row = [
                review_text(getattr(entity, "canonical_name", "")),
                review_id(key),
                review_text(opp.execution_unit),
                "独立范围" if lead.separate else "本机会",
                scoring_status(lead, score_map.get(key)),
                lead.dimension.value_cn,
                level_label(lead.level),
                review_text(lead.source_kind),
                review_text(lead.title),
                util.iso_date(lead.date),
                review_text(lead.locator),
                review_text(lead.excerpt, 32766),
                review_text(lead.reason),
                review_text(lead.next_step),
                sources.target(key, lead),
                review_id(lead.document_id),
                review_id(lead.claim_id),
                review_id(lead.observation_id),
                profile.covered,
                profile.coverage_percent,
                review_text(profile.maturity),
                estimate.anchor if estimate else None,
                review_text(estimate.basis) if estimate else "",
            ]
            # CSV readers can evaluate more prefixes than openpyxl, even after whitespace.
            rows.append([
                "'" + value
                if isinstance(value, str) and value.lstrip().startswith(_REVIEW_FORMULA_PREFIXES)
                else value
                for value in row
            ])
    return rows


def _presales_rows(
    assessments: Mapping[str, PresalesAssessment], entities: Any, opportunities: Any,
) -> list[list[Any]]:
    """Use the same queue and numeric coverage columns for Excel and CSV."""
    entity_map = _entity_index(entities)
    entries = sorted(
        (
            (assessment, opp) for opp in _as_items(opportunities)
            if isinstance(assessment := assessments.get(opp.opportunity_id), PresalesAssessment)
            and assessment.opportunity_id == opp.opportunity_id
        ),
        key=lambda pair: (pair[0].track.value, pair[0].research_order is None,
                          pair[0].research_order or 0, pair[0].opportunity_id),
    )
    rows = []
    for a, opp in entries:
        values: dict[str, list[str]] = {"verified": [], "estimated": []}
        for axis in a.axes:
            refs = (*axis.document_ids, *axis.claim_ids, axis.observation_id)
            lineage = "/".join(key for item in refs if (key := review_id(item)))
            values[axis.status].append(f"{axis.dimension.value_cn} {axis.anchor} 档 [{lineage}]")
        entity = entity_map.get(opp.entity_id)
        row = [
            a.track.value_cn, review_id(a.opportunity_id),
            review_text(getattr(entity, "canonical_name", "")), review_text(opp.execution_unit),
            review_id(opp.parent_opportunity_id or ""), "是" if a.representative else "否",
            a.action_label, a.reason,
            a.research_order, a.next_question, a.next_original, a.estimated_requests,
            a.window.value_cn, review_text(a.deadline or ""), review_text(a.deadline_tz),
            "已核" if a.scope_verified else "对象级研究线索", COMPLIANCE_LABELS[a.compliance],
            _enum_cn(a.business_tier), a.verified_total, a.lower, a.upper, a.match_strength,
            a.verified_weight, a.available_weight, a.information_weight,
            _join(values["verified"]), _join(values["estimated"]),
            _join(dim.value_cn for dim in a.conflicts),
            _join(dim.value_cn for dim in a.review_upgrades),
        ]
        rows.append([
            "'" + value if isinstance(value, str) and value.lstrip().startswith(
                _REVIEW_FORMULA_PREFIXES
            ) else value for value in row
        ])
    return rows


def _build_sheets(*, config: Any, run: Any, receipt: Any, entities: Any,
                  opportunities: Any, claims: Any, documents: Any, scores: Any,
                  gaps: Any, observations: Any, tasks: Any,
                  information_profiles: Mapping[str, InformationProfile] | None = None,
                  presales_assessments: Mapping[str, PresalesAssessment] | None = None,
                  ) -> dict[str, list[list[Any]]]:
    active_gaps = _active_gaps(_as_items(gaps), {str(opp.opportunity_id): opp for opp in _as_items(opportunities)})
    sheets = {
        "receipt": _rows_receipt(receipt, run),
        "entities_opportunities": _rows_entities_opportunities(entities, opportunities),
        "claims_documents": _rows_claims_documents(claims, documents),
        "tasks_observations": _rows_tasks_observations(tasks, observations),
        "scores": _rows_scores(scores, config, claims),
        "tiered": _rows_tiered(scores, entities, opportunities, config,
                               claims=claims, gaps=active_gaps),
        "gaps": _rows_gaps(active_gaps),
    }
    if information_profiles:
        sheets["review"] = _review_rows(
            information_profiles, entities, opportunities, scores, documents, observations
        )
    if presales_assessments:
        sheets["presales"] = _presales_rows(presales_assessments, entities, opportunities)
    return sheets


def _fit(row: Sequence[Any], width: int) -> list[Any]:
    values = list(row)
    if len(values) < width:
        values.extend([None] * (width - len(values)))
    return values[:width]


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #
def _openpyxl_or_none() -> Any:
    try:  # pragma: no cover - import guard
        import openpyxl  # type: ignore
    except ImportError:  # pragma: no cover
        return None
    return openpyxl


def _format_review_sheet(worksheet: Any, columns: list[str], excel: Any) -> None:
    """Keep the subject in view and show full review text beside its provenance."""
    worksheet.freeze_panes = "B2"
    worksheet.auto_filter.ref = worksheet.dimensions
    worksheet.sheet_properties.tabColor = "166A7B"
    worksheet.row_dimensions[1].height = 34
    header = excel.styles.PatternFill("solid", fgColor="12384B")
    secondary = excel.styles.PatternFill("solid", fgColor="F0F5F8")
    pending = excel.styles.PatternFill("solid", fgColor="DDF1FA")
    other = excel.styles.PatternFill("solid", fgColor="FCEBD4")
    wrapped = excel.styles.Alignment(wrap_text=True, vertical="top")
    for cell in worksheet[1]:
        cell.font = excel.styles.Font(bold=True, color="FFFFFF")
        cell.fill = header
        cell.alignment = excel.styles.Alignment(wrap_text=True, vertical="center")
        width = {"标题": 40, "摘录": 62, "疑点": 44, "下一步": 44, "位置": 32}
        worksheet.column_dimensions[cell.column_letter].width = width.get(cell.value, 22)
    link = columns.index("来源链接")
    scope = columns.index("范围")
    status = columns.index("计分状态")
    for row in worksheet.iter_rows(min_row=2):
        for cell in row:
            if cell.column != link + 1:
                cell.alignment = wrapped
            if cell.row % 2 == 0:
                cell.fill = secondary
        if row[scope].value == "独立范围":
            row[scope].fill = other
        elif row[status].value == "未计分":
            row[status].fill = pending
        if row[link].value:
            row[link].hyperlink = row[link].value
            row[link].style = "Hyperlink"


def export_workbook(path: str | Path, *, run: Any, receipt: Any, entities: Any,
                    opportunities: Any, claims: Any, documents: Any, scores: Any,
                    gaps: Any, observations: Any, tasks: Any, config: Any,
                    information_profiles: Mapping[str, InformationProfile] | None = None,
                    presales_assessments: Mapping[str, PresalesAssessment] | None = None,
                    ) -> str:
    """Export the frozen view to ``path`` (.xlsx) and return the written path.

    Falls back to a CSV directory next to ``path`` when openpyxl is unavailable.
    """
    openpyxl = _openpyxl_or_none()
    if openpyxl is None:  # pragma: no cover - dependency present in CI
        directory = Path(path)
        if directory.suffix.lower() in (".xlsx", ".xlsm"):
            directory = directory.with_suffix("")
        files = export_csv_dir(directory, run=run, receipt=receipt, entities=entities,
                               opportunities=opportunities, claims=claims,
                               documents=documents, scores=scores, gaps=gaps,
                               observations=observations, tasks=tasks, config=config,
                               information_profiles=information_profiles,
                               presales_assessments=presales_assessments)
        note = Path(directory) / "README.txt"
        note.write_text(
            "openpyxl 不可用：本目录为 CSV 兜底导出，每个工作表对应一个 CSV 文件。\n"
            f"共 {len(files)} 个文件。\n", encoding="utf-8")
        return str(directory)

    sheets = _build_sheets(config=config, run=run, receipt=receipt, entities=entities,
                           opportunities=opportunities, claims=claims, documents=documents,
                           scores=scores, gaps=gaps, observations=observations, tasks=tasks,
                           information_profiles=information_profiles,
                           presales_assessments=presales_assessments)
    specs = _sheet_specs(
        config, review=bool(sheets.get("review")), presales=bool(sheets.get("presales")),
    )
    target = Path(path)
    util.ensure_dir(target.parent)
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for spec in specs:
        worksheet = workbook.create_sheet(title=str(spec["name"])[:31])
        columns = [str(column) for column in spec["columns"]]
        worksheet.append(columns)
        source_rows = sheets.get(str(spec["source"]), [])
        for row in source_rows:
            worksheet.append([_safe_text(value) for value in _fit(row, len(columns))])
        if spec["source"] == "review":
            _format_review_sheet(worksheet, columns, openpyxl)
        elif spec["source"] == "presales":
            worksheet.freeze_panes = "D2"
            worksheet.auto_filter.ref = worksheet.dimensions
            for cell in worksheet[1]:
                worksheet.column_dimensions[cell.column_letter].width = max(16, len(cell.value) * 2)
        # text columns stay text; numeric values were already numbers on append
    workbook.save(str(target))
    return str(target)


_SHEET_FILENAME_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff._-]+")


def export_csv_dir(dir_path: str | Path, *, run: Any, receipt: Any, entities: Any,
                   opportunities: Any, claims: Any, documents: Any, scores: Any,
                   gaps: Any, observations: Any, tasks: Any, config: Any,
                   information_profiles: Mapping[str, InformationProfile] | None = None,
                   presales_assessments: Mapping[str, PresalesAssessment] | None = None,
                   ) -> list[str]:
    """Export one CSV per workbook sheet (UTF-8 with BOM) and return the paths."""
    sheets = _build_sheets(config=config, run=run, receipt=receipt, entities=entities,
                           opportunities=opportunities, claims=claims, documents=documents,
                           scores=scores, gaps=gaps, observations=observations, tasks=tasks,
                           information_profiles=information_profiles,
                           presales_assessments=presales_assessments)
    specs = _sheet_specs(
        config, review=bool(sheets.get("review")), presales=bool(sheets.get("presales")),
    )
    directory = util.ensure_dir(dir_path)
    written: list[str] = []
    for index, spec in enumerate(specs, start=1):
        name = str(spec["name"])
        filename = f"{index:02d}_{_SHEET_FILENAME_RE.sub('_', name).strip('_') or 'sheet'}.csv"
        target = directory / filename
        columns = [str(column) for column in spec["columns"]]
        source_rows = sheets.get(str(spec["source"]), [])
        with open(target, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(columns)
            for row in source_rows:
                fitted = _fit(row, len(columns))
                writer.writerow(["" if value is None else _safe_text(value) for value in fitted])
        written.append(str(target))
    return written

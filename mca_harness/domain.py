"""Domain model: batches, entities, opportunities, tasks, evidence, decisions.

Field names follow the business design and runtime (technical design) contracts.
Everything persisted by :mod:`mca_harness.store` is represented here; adapter
and runtime modules must not invent parallel record shapes.

Terminology
-----------
entity        a person (academic track) or a legal entity/group (industry)
opportunity   "this execution unit, for this task, in this time window"
claim         one verifiable fact bound to one document version and one unit
evidence      an accepted claim (``Claim.status == accepted``)
score         deterministic evaluation of one opportunity over the frozen facts
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from . import util


# --------------------------------------------------------------------------- #
# enums
# --------------------------------------------------------------------------- #
class _LabeledEnum(str, Enum):
    """String enum with a Chinese report label and stable serialisation."""

    @property
    def value_cn(self) -> str:  # pragma: no cover - trivial
        return self.value

    @classmethod
    def parse(cls, value):
        if isinstance(value, cls):
            return value
        if value is None:
            return None
        return cls(str(value))

    def __str__(self) -> str:  # keep f-strings readable
        return self.value


class Track(_LabeledEnum):
    ACADEMIC = "academic"
    INDUSTRY = "industry"

    @property
    def value_cn(self) -> str:
        return {"academic": "学术", "industry": "产业"}[self.value]


class Dimension(_LabeledEnum):
    DIRECTION = "direction"
    PAIN = "pain"
    PURCHASING_POWER = "purchasing_power"
    AUTOMATION = "automation"
    WILLINGNESS = "willingness"
    INTEGRATION = "integration"
    COMPLIANCE = "compliance"

    @property
    def value_cn(self) -> str:
        return {
            "direction": "方向契合度",
            "pain": "痛点强度",
            "purchasing_power": "购买力",
            "automation": "自动化与数字化基础",
            "willingness": "意愿与紧迫度",
            "integration": "集成可行性",
            "compliance": "合规与数据安全",
        }[self.value]


DIMENSIONS: tuple[Dimension, ...] = (
    Dimension.DIRECTION,
    Dimension.PAIN,
    Dimension.PURCHASING_POWER,
    Dimension.AUTOMATION,
    Dimension.WILLINGNESS,
    Dimension.INTEGRATION,
    Dimension.COMPLIANCE,
)

DIMENSION_ORDER: dict[str, int] = {d.value: i for i, d in enumerate(DIMENSIONS)}


class Tier(_LabeledEnum):
    PRIORITY = "priority"
    VERIFY = "verify"
    EXCLUDED = "excluded"

    @property
    def value_cn(self) -> str:
        return {
            "priority": "优先名单",
            "verify": "待验证名单",
            "excluded": "排除/不建议名单",
        }[self.value]


class RunStatus(_LabeledEnum):
    INITIALIZED = "initialized"
    RUNNING = "running"
    PARTIAL = "partial"
    FROZEN = "frozen"
    REPORTED = "reported"
    STOPPED = "stopped"
    FAILED = "failed"

    @property
    def value_cn(self) -> str:
        return {
            "initialized": "已初始化",
            "running": "运行中",
            "partial": "部分完成",
            "frozen": "已冻结",
            "reported": "已出报告",
            "stopped": "已停止",
            "failed": "失败",
        }[self.value]


class Stage(_LabeledEnum):
    INTAKE = "intake"
    ATTRIBUTION = "attribution"
    PLANNING = "planning"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    GAP_CHECK = "gap_check"
    FREEZING = "freezing"
    REPORTING = "reporting"
    DONE = "done"

    @property
    def value_cn(self) -> str:
        return {
            "intake": "受理与归属",
            "attribution": "主体与机会确认",
            "planning": "编排检索",
            "executing": "执行与读原件",
            "verifying": "核验与补查",
            "gap_check": "缺口复核",
            "freezing": "冻结与评分",
            "reporting": "出报告",
            "done": "完成",
        }[self.value]


class ResearchStatus(_LabeledEnum):
    CLARIFY_PENDING = "clarify_pending"
    QUEUED = "queued"
    RUNNING = "running"
    VERIFY_PENDING = "verify_pending"
    RECHECK_AVAILABLE = "recheck_available"
    FROZEN = "frozen"
    PARTIAL = "partial"

    @property
    def value_cn(self) -> str:
        return {
            "clarify_pending": "待澄清",
            "queued": "待执行",
            "running": "执行中",
            "verify_pending": "待核验",
            "recheck_available": "可补查",
            "frozen": "已冻结",
            "partial": "部分完成",
        }[self.value]


RESEARCH_TRANSITIONS: dict[str, set[str]] = {
    "clarify_pending": {"queued", "partial", "frozen"},
    "queued": {"running", "partial", "clarify_pending"},
    "running": {"verify_pending", "recheck_available", "partial", "frozen"},
    "verify_pending": {"recheck_available", "frozen", "partial"},
    "recheck_available": {"running", "frozen", "partial"},
    "partial": {"frozen", "recheck_available"},
    "frozen": {"recheck_available"},
}


class WindowStatus(_LabeledEnum):
    UNKNOWN = "unknown"
    IN_RESEARCH = "in_research"
    INTENT = "intent"
    OPEN_SOLICITATION = "open_solicitation"
    CLOSED_PENDING_RESULT = "closed_pending_result"
    AWARDED = "awarded"
    TERMINATED = "terminated"
    ACCEPTED = "accepted"
    OPERATIONAL = "operational"

    @property
    def value_cn(self) -> str:
        return {
            "unknown": "未知",
            "in_research": "在研",
            "intent": "采购意向",
            "open_solicitation": "开放征集",
            "closed_pending_result": "截止待结果",
            "awarded": "中标",
            "terminated": "终止",
            "accepted": "验收",
            "operational": "已投运",
        }[self.value]

    @property
    def closed(self) -> bool:
        """Closed for *the original* new-purchase opportunity."""
        return self.value in {"awarded", "terminated", "accepted", "operational"}

    @property
    def terminal_for_new_purchase(self) -> bool:
        return self.value in {"awarded", "terminated", "accepted", "operational"}


#: A closed window only closes its own opportunity; these states are what a
#: *new independent* task must look like before a child opportunity is created.
WINDOW_FORMAL_STATES = {"open_solicitation", "intent", "awarded", "terminated", "accepted", "operational"}
PROCUREMENT_DEADLINE_WINDOWS = frozenset({WindowStatus.INTENT, WindowStatus.OPEN_SOLICITATION,
                                         WindowStatus.CLOSED_PENDING_RESULT})


class ObsStatus(_LabeledEnum):
    OK = "ok"
    EMPTY = "empty"
    UNKNOWN_EMPTY = "unknown_empty"
    PARTIAL = "partial"
    DEGRADED = "degraded"
    BLOCKED = "blocked"

    @property
    def value_cn(self) -> str:
        return {
            "ok": "成功",
            "empty": "明确零命中",
            "unknown_empty": "空结果待核",
            "partial": "部分返回",
            "degraded": "降级/暂时失败",
            "blocked": "受限",
        }[self.value]

    @property
    def usable(self) -> bool:
        return self.value in {"ok", "partial"}

    @property
    def retryable(self) -> bool:
        return self.value in {"degraded"}


class TaskStatus(_LabeledEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"
    DEDUPED = "deduped"

    @property
    def value_cn(self) -> str:
        return {
            "queued": "待执行",
            "running": "执行中",
            "done": "已执行",
            "failed": "失败",
            "blocked": "受限",
            "skipped": "已跳过",
            "deduped": "重复合并",
        }[self.value]


class AccessLevel(_LabeledEnum):
    FULL_TEXT = "full_text"
    ARTICLE_TEXT = "article_text"
    ABSTRACT = "abstract"
    INDEX = "index"
    METADATA = "metadata"
    MANUAL_TRANSCRIPTION = "manual_transcription"

    @property
    def value_cn(self) -> str:
        return {
            "full_text": "全文",
            "article_text": "正文节选",
            "abstract": "摘要",
            "index": "索引记录",
            "metadata": "元数据",
            "manual_transcription": "人工转录",
        }[self.value]

    @property
    def rank(self) -> int:
        return {
            "full_text": 6,
            "article_text": 5,
            "abstract": 4,
            "index": 3,
            "metadata": 2,
            "manual_transcription": 1,
        }[self.value]


class Support(_LabeledEnum):
    SUPPORT = "support"
    REBUTTAL = "rebuttal"
    BACKGROUND = "background"

    @property
    def value_cn(self) -> str:
        return {"support": "支持", "rebuttal": "反证", "background": "背景"}[self.value]


class ClaimStatus(_LabeledEnum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CONFLICT = "conflict"
    GAP = "gap"

    @property
    def value_cn(self) -> str:
        return {
            "proposed": "待核",
            "accepted": "已接纳",
            "rejected": "已驳回",
            "conflict": "冲突",
            "gap": "缺证",
        }[self.value]


class ActionName(_LabeledEnum):
    SEARCH = "search"
    READ = "read"
    VERIFY = "verify"
    REQUEST_REVIEW = "request_review"
    FINISH = "finish"

    @property
    def value_cn(self) -> str:
        return {
            "search": "检索",
            "read": "读原件",
            "verify": "核验",
            "request_review": "转人工复核",
            "finish": "结束",
        }[self.value]


class DocType(_LabeledEnum):
    PROCUREMENT_NOTICE = "procurement_notice"
    ANNUAL_REPORT = "annual_report"
    PAPER = "paper"
    FACILITY_NOTICE = "facility_notice"
    PATENT = "patent"
    JOB_POST = "job_post"
    ACCREDITATION = "accreditation"
    STANDARD = "standard"
    NEWS = "news"
    PROJECT_RECORD = "project_record"
    PRODUCT_MANUAL = "product_manual"
    OTHER = "other"

    @property
    def value_cn(self) -> str:
        return {
            "procurement_notice": "采购文件",
            "annual_report": "年报/披露",
            "paper": "论文",
            "facility_notice": "共享平台通知",
            "patent": "专利",
            "job_post": "招聘",
            "accreditation": "资质/认可",
            "standard": "标准",
            "news": "新闻",
            "project_record": "项目记录",
            "product_manual": "产品手册",
            "other": "其他",
        }[self.value]


# --------------------------------------------------------------------------- #
# reason codes (deterministic, auditable)
# --------------------------------------------------------------------------- #
class RC:
    """Verification / runtime reason codes.  Stable strings for the ledger."""

    # verification accept
    OK_ACCEPTED = "OK_ACCEPTED"
    OK_ACCEPTED_WITH_REVIEW = "OK_ACCEPTED_WITH_REVIEW"
    # document / quote
    R_DOC_MISSING = "R_DOC_MISSING"
    R_DOC_TEXT_MISSING = "R_DOC_TEXT_MISSING"
    R_QUOTE_NOT_FOUND = "R_QUOTE_NOT_FOUND"
    R_QUOTE_TOO_SHORT = "R_QUOTE_TOO_SHORT"
    R_LOCATOR_MISSING = "R_LOCATOR_MISSING"
    R_ACCESS_LEVEL_INSUFFICIENT = "R_ACCESS_LEVEL_INSUFFICIENT"
    # time
    R_DATE_AFTER_CUTOFF = "R_DATE_AFTER_CUTOFF"
    R_DATE_OUT_OF_WINDOW = "R_DATE_OUT_OF_WINDOW"
    R_DATE_MISSING = "R_DATE_MISSING"
    # subject / scope
    R_UNIT_MISMATCH = "R_UNIT_MISMATCH"
    R_GROUP_SCOPE_NOT_ALLOWED = "R_GROUP_SCOPE_NOT_ALLOWED"
    R_SCOPE_UNCLEAR = "R_SCOPE_UNCLEAR"
    R_ENTITY_MISMATCH = "R_ENTITY_MISMATCH"
    # taxonomy
    R_KEY_UNKNOWN = "R_KEY_UNKNOWN"
    R_DIM_MISMATCH = "R_DIM_MISMATCH"
    R_FACT_CLASS_MISMATCH = "R_FACT_CLASS_MISMATCH"
    R_ANCHOR_UNSUPPORTED = "R_ANCHOR_UNSUPPORTED"
    R_REBUTTAL_NEEDED = "R_REBUTTAL_NEEDED"
    R_DEVICE_TABLE_REQUIRED = "R_DEVICE_TABLE_REQUIRED"
    R_DEVICE_ROW_MISSING = "R_DEVICE_ROW_MISSING"
    R_JOINT_VALIDATION_REQUIRED = "R_JOINT_VALIDATION_REQUIRED"
    # conflict / review
    R_CONFLICT = "R_CONFLICT"
    R_REVIEW_REQUIRED = "R_REVIEW_REQUIRED"
    R_SOURCE_NOT_INDEPENDENT = "R_SOURCE_NOT_INDEPENDENT"
    # runtime / policy
    P_POLICY_DENIED = "P_POLICY_DENIED"
    P_TOOL_NOT_ALLOWED = "P_TOOL_NOT_ALLOWED"
    P_BUDGET_EXHAUSTED = "P_BUDGET_EXHAUSTED"
    P_DUPLICATE_TASK = "P_DUPLICATE_TASK"
    P_DEPENDENCY_UNMET = "P_DEPENDENCY_UNMET"
    P_ACTION_INVALID = "P_ACTION_INVALID"
    P_STAGE_GATE = "P_STAGE_GATE"
    # stop reasons
    S_NO_NEW_FACT = "S_NO_NEW_FACT"
    S_REPEAT_SOURCE = "S_REPEAT_SOURCE"
    S_BUDGET = "S_BUDGET"
    S_ACCESS_BLOCKED = "S_ACCESS_BLOCKED"
    S_REVIEWABLE = "S_REVIEWABLE"
    S_REVIEW_REQUESTED = "S_REVIEW_REQUESTED"
    S_CUTOFF_REACHED = "S_CUTOFF_REACHED"
    S_MAX_ROUNDS = "S_MAX_ROUNDS"
    S_NO_VIABLE_EVIDENCE_ROUTE = "S_NO_VIABLE_EVIDENCE_ROUTE"
    S_TOOL_FAILED = "S_TOOL_FAILED"
    S_BAN_STOP = "S_BAN_STOP"
    S_WINDOW_CLOSED = "S_WINDOW_CLOSED"
    S_ACADEMIC_INTENT_STOPPED = "S_ACADEMIC_INTENT_STOPPED"
    S_INDUSTRY_SCOPE_EXCLUDED = "S_INDUSTRY_SCOPE_EXCLUDED"
    S_INDUSTRY_INTENT_STOPPED = "S_INDUSTRY_INTENT_STOPPED"
    S_WINDOW_DEADLINE = "S_WINDOW_DEADLINE"
    S_CANCELLED = "S_CANCELLED"

    # recovery / lifecycle / governance events (audit-visible, not rejections)
    N_PENDING_OBS_RECOVERED = "N_PENDING_OBS_RECOVERED"
    N_FAILED_TASK_RETRIED = "N_FAILED_TASK_RETRIED"
    N_WINDOW_DEADLINE = "N_WINDOW_DEADLINE"
    N_WINDOW_SAME_DAY_AMBIGUOUS = "N_WINDOW_SAME_DAY_AMBIGUOUS"
    N_FOLLOWUP_OPPORTUNITY = "N_FOLLOWUP_OPPORTUNITY"
    N_CONFLICT_RESOLVED = "N_CONFLICT_RESOLVED"
    N_PII_REDACTED = "N_PII_REDACTED"
    P_REPORT_PUBLISH_DENIED = "P_REPORT_PUBLISH_DENIED"
    P_CLAIM_SUBMIT_DENIED = "P_CLAIM_SUBMIT_DENIED"
    P_RETENTION_REQUIRED = "P_RETENTION_REQUIRED"

    #: codes that make a claim "inside" the ledger but not usable for scoring
    REJECT_CODES = frozenset(
        {
            R_DOC_MISSING, R_DOC_TEXT_MISSING, R_QUOTE_NOT_FOUND, R_QUOTE_TOO_SHORT,
            R_LOCATOR_MISSING, R_ACCESS_LEVEL_INSUFFICIENT, R_DATE_AFTER_CUTOFF,
            R_DATE_OUT_OF_WINDOW, R_DATE_MISSING, R_UNIT_MISMATCH,
            R_GROUP_SCOPE_NOT_ALLOWED, R_ENTITY_MISMATCH, R_KEY_UNKNOWN,
            R_DIM_MISMATCH, R_FACT_CLASS_MISMATCH, R_ANCHOR_UNSUPPORTED,
            R_REBUTTAL_NEEDED, R_SOURCE_NOT_INDEPENDENT,
        }
    )


REASON_LABELS: dict[str, str] = {
    RC.OK_ACCEPTED: "接纳",
    RC.R_DOC_MISSING: "原件未登记",
    RC.R_DOC_TEXT_MISSING: "原件正文未保存",
    RC.R_QUOTE_NOT_FOUND: "引文未能在原件中定位",
    RC.R_QUOTE_TOO_SHORT: "引文过短无法定位",
    RC.R_LOCATOR_MISSING: "缺少页码或段落定位",
    RC.R_ACCESS_LEVEL_INSUFFICIENT: "读取层级不足",
    RC.R_DATE_AFTER_CUTOFF: "公开日晚于研究截止日",
    RC.R_DATE_OUT_OF_WINDOW: "公开日超出时间窗",
    RC.R_DATE_MISSING: "缺少公开日",
    RC.R_UNIT_MISMATCH: "适用单元与本机会不一致",
    RC.R_GROUP_SCOPE_NOT_ALLOWED: "集团口径不得直接用于基地判断",
    RC.R_SCOPE_UNCLEAR: "适用范围不清",
    RC.R_ENTITY_MISMATCH: "主体不一致",
    RC.R_KEY_UNKNOWN: "判断键未登记",
    RC.R_DIM_MISMATCH: "维度与判断键不符",
    RC.R_FACT_CLASS_MISMATCH: "事实类别与判断键不符",
    RC.R_ANCHOR_UNSUPPORTED: "拟议锚点缺少所需证据",
    RC.R_REBUTTAL_NEEDED: "0 分需反证",
    RC.R_DEVICE_TABLE_REQUIRED: "缺公司设备表版本",
    RC.R_DEVICE_ROW_MISSING: "设备表无对应行",
    RC.R_JOINT_VALIDATION_REQUIRED: "缺联合验证记录",
    RC.R_CONFLICT: "存在未解决冲突",
    RC.R_REVIEW_REQUIRED: "需要人工复核",
    RC.R_SOURCE_NOT_INDEPENDENT: "与已有来源非独立",
    RC.P_TOOL_NOT_ALLOWED: "工具不在本批白名单",
    RC.P_BUDGET_EXHAUSTED: "预算耗尽",
    RC.P_DUPLICATE_TASK: "重复任务已合并",
    RC.P_DEPENDENCY_UNMET: "前置任务未完成",
    RC.P_ACTION_INVALID: "动作提议不合契约",
    RC.P_STAGE_GATE: "当前阶段不允许该动作",
    RC.S_NO_NEW_FACT: "连续无新增可用事实",
    RC.S_REPEAT_SOURCE: "重复同源检索",
    RC.S_BUDGET: "批次预算耗尽",
    RC.S_ACCESS_BLOCKED: "来源访问受限",
    RC.S_REVIEWABLE: "结论已可复核",
    RC.S_REVIEW_REQUESTED: "已转人工复核",
    RC.S_CUTOFF_REACHED: "到达研究截止",
    RC.S_MAX_ROUNDS: "达到补查轮次上限",
    RC.S_NO_VIABLE_EVIDENCE_ROUTE: "尚有缺口，当前可核补查入口已查尽",
    RC.S_TOOL_FAILED: "工具失败且不可重试",
    RC.S_BAN_STOP: "已核禁联，立即停止该机会",
    RC.S_WINDOW_CLOSED: "该机会窗口已关闭，停止原新购研究",
    RC.S_ACADEMIC_INTENT_STOPPED: "学术机会已有明确的建设意愿反证，停止推进",
    RC.S_INDUSTRY_SCOPE_EXCLUDED: "已核实该产业执行单元缺少相关材料任务，停止推进",
    RC.S_INDUSTRY_INTENT_STOPPED: "产业机会已有明确的建设意愿反证，停止推进",
    RC.S_WINDOW_DEADLINE: "该机会已过采购截止日，转待验证",
    RC.S_CANCELLED: "宿主取消：停止当前研究并保留已得证据",
    RC.N_PENDING_OBS_RECOVERED: "恢复已提交但未读取的观察",
    RC.N_FAILED_TASK_RETRIED: "重试上次失败的任务",
    RC.N_WINDOW_DEADLINE: "从公开文本提取采购/建设截止日期",
    RC.N_WINDOW_SAME_DAY_AMBIGUOUS: "同日相反采购事件，窗口保持待核",
    RC.N_FOLLOWUP_OPPORTUNITY: "关闭窗口后另建独立后续机会",
    RC.N_CONFLICT_RESOLVED: "冲突已由复核人裁决",
    RC.N_PII_REDACTED: "入库文本已按隐私策略脱敏",
    RC.P_REPORT_PUBLISH_DENIED: "本批策略不允许发布报告",
    RC.P_CLAIM_SUBMIT_DENIED: "本批策略不允许提交事实",
    RC.P_RETENTION_REQUIRED: "存在超过留存期的文档，需要归档或删除",
    "N_ANCHOR_CLAMPED": "提议锚点已按事实类别钳制",
    "N_WINDOW_UNMATCHED_SCOPE": "同机构其他标包的采购事件，仅作背景，不关闭本机会",
    "N_UNDATED_EVIDENCE": "原件未标公开日，保留可核事实",
}


def reason_label(code: str | None) -> str:
    if not code:
        return ""
    return REASON_LABELS.get(code, code)


# --------------------------------------------------------------------------- #
# serialisation helpers
# --------------------------------------------------------------------------- #
def _dump(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (_dt.date, _dt.datetime)):
        return value.isoformat()
    if dataclasses.is_dataclass(value):
        return {f.name: _dump(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _dump(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_dump(v) for v in value]
    return value


def _get_enum(cls, value):
    if value is None:
        return None
    return value if isinstance(value, cls) else cls(str(value))


def _get_date(value) -> str | None:
    return util.iso_date(value)


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def record_attr(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a domain dataclass or a plain mapping."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def enum_value(value: Any) -> Any:
    """Return an enum's ``.value`` when present, otherwise the value itself."""
    return getattr(value, "value", value)


def parse_dimension(value: Any) -> Dimension | None:
    """Parse a :class:`Dimension` from an enum or string, returning ``None`` if invalid."""
    if value is None:
        return None
    if isinstance(value, Dimension):
        return value
    try:
        return Dimension(str(value))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
@dataclass
class Run:
    run_id: str
    cutoff_date: str
    cutoff_tz: str = util.TZ_SHANGHAI
    tracks: tuple[str, ...] = ("academic", "industry")
    material_scope: tuple[str, ...] = ()
    roster_version: str = ""
    config_digest: str = ""
    config_versions: dict[str, str] = field(default_factory=dict)
    policy_digest: str = ""
    prompt_version: str = ""
    tool_capability_snapshot: dict[str, Any] = field(default_factory=dict)
    seed: int = 20261125
    budget: dict[str, Any] = field(default_factory=dict)
    input_digest: str = ""
    status: RunStatus = RunStatus.INITIALIZED
    device_table_version: str | None = None
    created_at: str = ""
    notes: str = ""

    def to_dict(self) -> dict:
        d = _dump(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Run":
        data = dict(d)
        data["status"] = _get_enum(RunStatus, data.get("status", "initialized"))
        data["tracks"] = tuple(_as_list(data.get("tracks")))
        data["material_scope"] = tuple(_as_list(data.get("material_scope")))
        return cls(**data)


@dataclass
class Entity:
    entity_id: str
    run_id: str
    track: Track
    canonical_name: str
    aliases: tuple[str, ...] = ()
    primary_unit: str | None = None
    group_name: str | None = None
    raw_row_no: int | None = None
    identity_status: str = "pending"  # verified | pending | ambiguous
    identity_evidence: tuple[str, ...] = ()
    material_direction: str | None = None
    title_label: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict:
        d = _dump(self)
        d["track"] = self.track.value
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Entity":
        data = dict(d)
        data["track"] = _get_enum(Track, data.get("track"))
        data["aliases"] = tuple(_as_list(data.get("aliases")))
        data["identity_evidence"] = tuple(_as_list(data.get("identity_evidence")))
        return cls(**data)

    @property
    def display(self) -> str:
        unit = self.primary_unit or self.group_name or ""
        return f"{self.canonical_name}（{unit}）" if unit else self.canonical_name


@dataclass(frozen=True)
class RequiredModule:
    """An explicitly registered phase-one module against one versioned device row."""

    name: str
    device_version: str
    device_row: int

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RequiredModule":
        if not isinstance(data, Mapping):
            raise ValueError("每个必需模块须提供模块名、设备表版本和行号")
        name = data.get("name")
        version = data.get("device_version")
        row = str(data.get("device_row") or "").strip()
        if (not isinstance(name, str) or not util.norm_text(name)
                or not isinstance(version, str) or not version.strip()
                or not row.isascii() or not row.isdecimal() or int(row) < 1):
            raise ValueError("必需模块须包含 name、device_version 和正整数 device_row")
        return cls(util.norm_text(name), version.strip(), int(row))


@dataclass
class Opportunity:
    opportunity_id: str
    run_id: str
    entity_id: str
    track: Track
    execution_unit: str
    experiment_stage: str
    opportunity_type: str = "research_task"
    buyer: str | None = None
    project_ref: str | None = None
    parent_opportunity_id: str | None = None
    title: str = ""
    stage: str = "intake"
    site: str | None = None
    usage_department: str | None = None
    instrument_manager: str | None = None
    budget_owner: str | None = None
    security_reviewer: str | None = None
    research_status: ResearchStatus = ResearchStatus.QUEUED
    window_status: WindowStatus = WindowStatus.UNKNOWN
    window_deadline: str | None = None
    window_tz: str = util.TZ_SHANGHAI
    notes: str = ""
    created_at: str = ""
    updated_at: str = ""
    required_modules: tuple[RequiredModule, ...] = ()
    origin_document_id: str | None = None
    unit_aliases: tuple[str, ...] = ()
    lot_ref: str | None = None

    def to_dict(self) -> dict:
        d = _dump(self)
        if not self.required_modules:
            d.pop("required_modules")
        if not self.origin_document_id:
            d.pop("origin_document_id")
        if not self.unit_aliases:
            d.pop("unit_aliases")
        if not self.lot_ref:
            d.pop("lot_ref")
        d["track"] = self.track.value
        d["research_status"] = self.research_status.value
        d["window_status"] = self.window_status.value
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Opportunity":
        data = dict(d)
        data["track"] = _get_enum(Track, data.get("track"))
        data["research_status"] = _get_enum(ResearchStatus, data.get("research_status", "queued"))
        data["window_status"] = _get_enum(WindowStatus, data.get("window_status", "unknown"))
        data["required_modules"] = tuple(
            RequiredModule.from_dict(module) for module in data.get("required_modules") or ()
        )
        data["unit_aliases"] = tuple(data.get("unit_aliases") or ())
        return cls(**data)

    @property
    def key(self) -> tuple[str, str]:
        return (self.opportunity_id, self.execution_unit)


@dataclass
class QueryTask:
    task_id: str
    run_id: str
    opportunity_id: str
    card_id: str
    target_gap: str
    tool: str
    sources: tuple[str, ...] = ()
    params: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    budget_requests: int = 1
    query_version: int = 1
    idempotency_key: str = ""
    status: TaskStatus = TaskStatus.QUEUED
    attempts: int = 0
    created_at: str = ""
    updated_at: str = ""
    last_error: str | None = None
    stop_reason: str | None = None

    def to_dict(self) -> dict:
        d = _dump(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "QueryTask":
        data = dict(d)
        data["status"] = _get_enum(TaskStatus, data.get("status", "queued"))
        data["sources"] = tuple(_as_list(data.get("sources")))
        data["depends_on"] = tuple(_as_list(data.get("depends_on")))
        return cls(**data)


@dataclass
class ObservationItem:
    """One normalised hit inside a tool observation."""

    item_id: str
    title: str
    url: str = ""
    publisher: str = ""
    source_id: str = ""
    source_family: str = ""
    publish_date: str | None = None
    event_date: str | None = None
    doc_type: str = "other"
    access_level: str = "metadata"
    snippet: str = ""
    rank: int = 0
    identifiers: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return _dump(self)

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "ObservationItem":
        return cls(**dict(d))


@dataclass
class ToolObservation:
    observation_id: str
    run_id: str
    opportunity_id: str
    task_id: str
    tool: str
    actual_params: dict[str, Any] = field(default_factory=dict)
    status: ObsStatus = ObsStatus.OK
    per_source: dict[str, Any] = field(default_factory=dict)
    items: tuple[ObservationItem, ...] = ()
    document_ids: tuple[str, ...] = ()
    request_count: int = 1
    latency_ms: int = 0
    retry_count: int = 0
    error: str | None = None
    stop_reason: str | None = None
    read_at: str | None = None
    created_at: str = ""
    article_reading: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = _dump(self)
        d["status"] = self.status.value
        d["items"] = [i.to_dict() for i in self.items]
        if not self.article_reading:
            d.pop("article_reading", None)
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "ToolObservation":
        data = dict(d)
        data["status"] = _get_enum(ObsStatus, data.get("status", "ok"))
        data["items"] = tuple(ObservationItem.from_dict(i) for i in _as_list(data.get("items")))
        data["document_ids"] = tuple(_as_list(data.get("document_ids")))
        return cls(**data)

    @property
    def item_count(self) -> int:
        return len(self.items)


@dataclass
class DocumentVersion:
    document_id: str
    run_id: str
    source_id: str
    url: str
    publisher: str = ""
    title: str = ""
    doc_type: DocType = DocType.OTHER
    source_family: str = ""
    publish_date: str | None = None
    event_date: str | None = None
    fiscal_year: str | None = None
    fetched_at: str = ""
    content_fingerprint: str = ""
    access_level: AccessLevel = AccessLevel.METADATA
    locator_kind: str = "none"  # page | paragraph | section | table_row | none
    snapshot_path: str = ""
    text_chars: int = 0
    language: str = "zh"
    parent_document_id: str | None = None
    related_document_ids: tuple[str, ...] = ()
    version_label: str = ""
    notes: str = ""
    identifiers: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = _dump(self)
        d["doc_type"] = self.doc_type.value
        d["access_level"] = self.access_level.value
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "DocumentVersion":
        data = dict(d)
        data["doc_type"] = _get_enum(DocType, data.get("doc_type", "other"))
        data["access_level"] = _get_enum(AccessLevel, data.get("access_level", "metadata"))
        data["related_document_ids"] = tuple(_as_list(data.get("related_document_ids")))
        return cls(**data)


@dataclass(frozen=True)
class CitationExcerpt:
    """Another source passage in the claim's archived document version."""

    quote: str
    locator: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CitationExcerpt":
        if (not isinstance(value, Mapping) or set(value) != {"quote", "locator"}
                or not all(isinstance(part, str) for part in value.values())):
            raise ValueError("citation requires quote and locator strings")
        return cls(quote=value["quote"], locator=value["locator"])


def _read_additional_citations(data: Mapping[str, Any]) -> tuple[CitationExcerpt, ...]:
    excerpts = data.get("additional_citations", ())
    if not isinstance(excerpts, (tuple, list)):
        raise ValueError("additional_citations must be an array")
    return tuple(CitationExcerpt.from_dict(value) for value in excerpts)


@dataclass
class ClaimProposal:
    """A candidate fact proposed by the reading role (model or rule reader)."""

    judgment_key: str
    dimension: Dimension
    fact: str
    quote: str
    locator: str
    document_id: str
    source_id: str = ""
    support: Support = Support.SUPPORT
    proposed_anchor: int | None = None
    applicable_unit: str = ""
    claim_scope: str = "unit"  # unit | group | institution
    fact_class: str = ""
    device_row: str | None = None
    device_version: str | None = None
    candidate_opportunity_id: str | None = None
    notes: str = ""
    additional_citations: tuple[CitationExcerpt, ...] = ()

    @property
    def citations(self) -> tuple[CitationExcerpt, ...]:
        return (CitationExcerpt(self.quote, self.locator), *self.additional_citations)

    def to_dict(self) -> dict:
        d = _dump(self)
        d["dimension"] = self.dimension.value
        d["support"] = self.support.value
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "ClaimProposal":
        data = dict(d)
        data["dimension"] = _get_enum(Dimension, data.get("dimension"))
        data["support"] = _get_enum(Support, data.get("support", "support"))
        data["additional_citations"] = _read_additional_citations(data)
        return cls(**data)


@dataclass
class Claim:
    claim_id: str
    run_id: str
    opportunity_id: str
    entity_id: str
    judgment_key: str
    dimension: Dimension
    fact: str
    quote: str
    locator: str
    document_id: str
    source_id: str = ""
    support: Support = Support.SUPPORT
    claim_scope: str = "unit"
    applicable_unit: str = ""
    fact_class: str = ""
    status: ClaimStatus = ClaimStatus.PROPOSED
    reason_code: str = ""
    reasons: tuple[str, ...] = ()
    proposed_anchor: int | None = None
    validated_anchor: int | None = None
    device_row: str | None = None
    device_version: str | None = None
    proposer: str = ""
    reviewer: str = ""
    evidence_independence_key: str = ""
    created_at: str = ""
    verified_at: str = ""
    supersedes: str | None = None
    additional_citations: tuple[CitationExcerpt, ...] = ()
    review_card_id: str = ""

    @property
    def citations(self) -> tuple[CitationExcerpt, ...]:
        return (CitationExcerpt(self.quote, self.locator), *self.additional_citations)

    def to_dict(self) -> dict:
        d = _dump(self)
        d["dimension"] = self.dimension.value
        d["support"] = self.support.value
        d["status"] = self.status.value
        if not self.review_card_id:
            d.pop("review_card_id")
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Claim":
        data = dict(d)
        data["dimension"] = _get_enum(Dimension, data.get("dimension"))
        data["support"] = _get_enum(Support, data.get("support", "support"))
        data.pop("confidence", None)  # Historical ledgers still carry this field.
        data["status"] = _get_enum(ClaimStatus, data.get("status", "proposed"))
        data["reasons"] = tuple(_as_list(data.get("reasons")))
        data["additional_citations"] = _read_additional_citations(data)
        return cls(**data)


@dataclass
class ClaimDecision:
    status: ClaimStatus
    reason_code: str
    reasons: tuple[str, ...] = ()
    claim: Claim | None = None
    needs_review: bool = False

    @property
    def accepted(self) -> bool:
        return self.status is ClaimStatus.ACCEPTED


@dataclass
class Conflict:
    conflict_id: str
    run_id: str
    opportunity_id: str
    judgment_key: str
    claim_ids: tuple[str, ...]
    status: str = "open"  # open | resolved
    resolution: str = ""
    reviewer: str = ""
    resolution_reason: str = ""
    created_at: str = ""
    resolved_at: str = ""

    def to_dict(self) -> dict:
        return _dump(self)


@dataclass
class DimensionScore:
    dimension: Dimension
    anchor: int | None = None
    claim_ids: tuple[str, ...] = ()
    fact_classes: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    required_module_levels: dict[str, int | None] = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = _dump(self)
        if not self.required_module_levels:
            d.pop("required_module_levels")
        d["dimension"] = self.dimension.value
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "DimensionScore":
        data = dict(d)
        data["dimension"] = _get_enum(Dimension, data.get("dimension"))
        data.pop("confidence", None)
        data["claim_ids"] = tuple(_as_list(data.get("claim_ids")))
        data["fact_classes"] = tuple(_as_list(data.get("fact_classes")))
        data["notes"] = tuple(_as_list(data.get("notes")))
        return cls(**data)


@dataclass(frozen=True)
class PilotPlan:
    stage: str
    process: str
    action: str
    measurement: str
    takeover: str
    stop: str
    claim_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorkflowStep:
    status: str
    reason: str
    claim_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class BusinessWorkflow:
    association: WorkflowStep
    intent: WorkflowStep
    need: WorkflowStep
    intent_scope: str = ""
    pilot: PilotPlan | None = None
    scope_bound: bool | None = None

    @property
    def stopped(self) -> bool:
        return self.association.status == "stopped" or self.intent.status == "stopped"

    def to_dict(self) -> dict:
        data = _dump(self)
        if self.scope_bound is None:
            data.pop("scope_bound", None)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BusinessWorkflow":
        fields = dict(data)
        for name in ("association", "intent", "need", "pilot"):
            if fields.get(name) is None:
                continue
            values = dict(fields[name])
            values["claim_ids"] = tuple(values.get("claim_ids") or ())
            fields[name] = (PilotPlan if name == "pilot" else WorkflowStep)(**values)
        return cls(**fields)


# Keep the names accepted by callers of the original academic-only workflow.
AcademicStep = WorkflowStep
AcademicWorkflow = BusinessWorkflow


@dataclass
class OpportunityScore:
    """Frozen deterministic evaluation of one opportunity."""

    score_id: str
    run_id: str
    opportunity_id: str
    track: Track
    dimensions: dict[str, DimensionScore] = field(default_factory=dict)
    s: float | None = None          # formal total when all seven dimensions scored
    l: float | None = None          # lower bound when dimensions are missing
    u: float | None = None          # upper bound
    coverage: float | None = None   # proven weight share (0..1)
    complete: bool = False
    tier: Tier | None = None
    rank: int | None = None
    reasons: tuple[str, ...] = ()
    risk: tuple[str, ...] = ()
    qualification: dict[str, Any] = field(default_factory=dict)
    window_status: str = "unknown"
    evidence_digest: str = ""
    config_digest: str = ""
    ordering: dict[str, Any] = field(default_factory=dict)
    computed_at: str = ""
    academic_workflow: BusinessWorkflow | None = None
    industry_workflow: BusinessWorkflow | None = None

    def to_dict(self) -> dict:
        data = {
            "score_id": self.score_id,
            "run_id": self.run_id,
            "opportunity_id": self.opportunity_id,
            "track": self.track.value,
            "dimensions": {k: v.to_dict() for k, v in self.dimensions.items()},
            "s": self.s, "l": self.l, "u": self.u, "coverage": self.coverage,
            "complete": self.complete,
            "tier": self.tier.value if self.tier else None,
            "rank": self.rank,
            "reasons": list(self.reasons),
            "risk": list(self.risk),
            "qualification": self.qualification,
            "window_status": self.window_status,
            "evidence_digest": self.evidence_digest,
            "config_digest": self.config_digest,
            "ordering": self.ordering,
            "computed_at": self.computed_at,
        }
        for name in ("academic_workflow", "industry_workflow"):
            workflow = getattr(self, name)
            if workflow is not None:
                data[name] = workflow.to_dict()
        return data

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "OpportunityScore":
        data = dict(d)
        data["track"] = _get_enum(Track, data.get("track"))
        data["tier"] = _get_enum(Tier, data.get("tier"))
        data.pop("confidence", None)
        data["ordering"] = dict(data.get("ordering") or {})
        data["ordering"].pop("confidence_rank", None)
        data["dimensions"] = {k: DimensionScore.from_dict(v) for k, v in (data.get("dimensions") or {}).items()}
        data["reasons"] = tuple(_as_list(data.get("reasons")))
        data["risk"] = tuple(_as_list(data.get("risk")))
        for name in ("academic_workflow", "industry_workflow"):
            if data.get(name) is not None:
                data[name] = BusinessWorkflow.from_dict(data[name])
        return cls(**data)

    @property
    def business_workflow(self) -> BusinessWorkflow | None:
        return self.industry_workflow if self.track == Track.INDUSTRY else self.academic_workflow

    @property
    def formal(self) -> bool:
        return self.s is not None


@dataclass
class Gap:
    gap_id: str
    run_id: str
    opportunity_id: str
    reason_code: str
    description: str
    dimension: Dimension | None = None
    judgment_key: str | None = None
    suggested_cards: tuple[str, ...] = ()
    priority: float = 0.0
    status: str = "open"  # open | closed
    created_at: str = ""

    def to_dict(self) -> dict:
        d = _dump(self)
        d["dimension"] = self.dimension.value if self.dimension else None
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Gap":
        data = dict(d)
        data["dimension"] = _get_enum(Dimension, data.get("dimension"))
        data["suggested_cards"] = tuple(_as_list(data.get("suggested_cards")))
        return cls(**data)


@dataclass
class Snapshot:
    snapshot_id: str
    run_id: str
    created_at: str
    config_digest: str
    evidence_digest: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return _dump(self)


@dataclass
class AuditEvent:
    event_id: str
    run_id: str
    stage: str
    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    opportunity_id: str | None = None
    task_id: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict:
        return _dump(self)


@dataclass
class Checkpoint:
    checkpoint_id: str
    run_id: str
    opportunity_id: str
    stage: str
    state: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict:
        return _dump(self)

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Checkpoint":
        data = dict(d)
        return cls(**data)


@dataclass
class ActionProposal:
    """The only shape a planner may return (technical design §3.2)."""

    action: ActionName
    target_gap: str = ""
    card_id: str | None = None
    tool: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    expected_evidence: tuple[str, ...] = ()
    stop_reason: str | None = None
    rationale_tags: tuple[str, ...] = ()
    query_version: int = 1
    decision_summary: str = ""

    def to_dict(self) -> dict:
        d = _dump(self)
        d["action"] = self.action.value
        if not self.decision_summary:
            d.pop("decision_summary", None)
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "ActionProposal":
        data = dict(d)
        data["action"] = _get_enum(ActionName, data.get("action"))
        data["depends_on"] = tuple(_as_list(data.get("depends_on")))
        data["expected_evidence"] = tuple(_as_list(data.get("expected_evidence")))
        data["rationale_tags"] = tuple(_as_list(data.get("rationale_tags")))
        return cls(**data)


# --------------------------------------------------------------------------- #
# validators (structural only; semantics live in evidence.decision)
# --------------------------------------------------------------------------- #
def validate_run(run: Run) -> list[str]:
    errors: list[str] = []
    if not run.run_id:
        errors.append("run_id required")
    if not util.parse_date(run.cutoff_date):
        errors.append("cutoff_date must be an ISO date")
    if not run.tracks:
        errors.append("at least one track required")
    for track in run.tracks:
        if track not in {t.value for t in Track}:
            errors.append(f"unknown track: {track}")
    if not util.parse_datetime(run.created_at) and run.created_at:
        errors.append("created_at must be an ISO datetime")
    return errors


def validate_entity(entity: Entity) -> list[str]:
    errors: list[str] = []
    if not entity.entity_id:
        errors.append("entity_id required")
    if not entity.canonical_name:
        errors.append("canonical_name required")
    if entity.track not in (Track.ACADEMIC, Track.INDUSTRY):
        errors.append("track invalid")
    if entity.identity_status not in {"verified", "pending", "ambiguous"}:
        errors.append("identity_status invalid")
    return errors


def validate_opportunity(opp: Opportunity) -> list[str]:
    errors: list[str] = []
    for name in ("opportunity_id", "run_id", "entity_id", "execution_unit", "experiment_stage"):
        if not getattr(opp, name):
            errors.append(f"{name} required")
    if opp.track not in (Track.ACADEMIC, Track.INDUSTRY):
        errors.append("track invalid")
    if opp.research_status.value not in RESEARCH_TRANSITIONS:
        errors.append("research_status invalid")
    if opp.window_status.value not in {w.value for w in WindowStatus}:
        errors.append("window_status invalid")
    if opp.track is Track.ACADEMIC:
        for forbidden in ("experimental_method",):
            pass
    return errors


def validate_action(
    proposal: ActionProposal,
    *,
    allowed_tools: Iterable[str],
    allowed_cards: Iterable[str],
    allowed_actions: Iterable[str] = ("search", "read", "verify", "request_review", "finish"),
) -> list[str]:
    """Structural + whitelist checks before the host executes anything."""
    errors: list[str] = []
    if proposal is None:
        return ["proposal is None"]
    if proposal.action.value not in set(allowed_actions):
        errors.append(f"action not allowed: {proposal.action.value}")
    allowed_tools = set(allowed_tools)
    allowed_cards = set(allowed_cards)
    if proposal.action in (ActionName.SEARCH, ActionName.READ):
        if not proposal.tool:
            errors.append("tool required for search/read")
        elif proposal.tool not in allowed_tools:
            errors.append(f"tool not registered/allowed: {proposal.tool}")
        if not proposal.target_gap:
            errors.append("target_gap required")
    if proposal.action is ActionName.SEARCH:
        if not proposal.card_id:
            errors.append("card_id required for search")
        elif proposal.card_id not in allowed_cards:
            errors.append(f"card not available in this batch: {proposal.card_id}")
        if not isinstance(proposal.params, dict) or not proposal.params:
            errors.append("params required for search")
    if proposal.action is ActionName.READ:
        params = proposal.params or {}
        if not (params.get("url") or params.get("document_ref")):
            errors.append("read requires url or document_ref")
    if proposal.action is ActionName.VERIFY:
        if not proposal.target_gap and not proposal.params.get("claim_id"):
            errors.append("verify requires claim_id or target_gap")
    if proposal.action is ActionName.FINISH:
        if not proposal.stop_reason:
            errors.append("finish requires stop_reason")
    for value in list(proposal.params.values()) if isinstance(proposal.params, dict) else []:
        if isinstance(value, str) and len(value) > 4000:
            errors.append("param too long")
            break
    return errors


def validate_task(task: QueryTask, *, allowed_tools: Iterable[str]) -> list[str]:
    errors: list[str] = []
    if task.tool not in set(allowed_tools):
        errors.append(f"tool not allowed: {task.tool}")
    if not task.card_id:
        errors.append("card_id required")
    if task.budget_requests < 1:
        errors.append("budget_requests must be >= 1")
    if task.query_version < 1:
        errors.append("query_version must be >= 1")
    if not task.idempotency_key:
        errors.append("idempotency_key required")
    return errors


def validate_claim_proposal(proposal: ClaimProposal, *, judgment_keys: Mapping[str, Any]) -> list[str]:
    """Structural validation only; the verifier performs semantic checks."""
    errors: list[str] = []
    if not proposal.judgment_key:
        errors.append("judgment_key required")
    elif proposal.judgment_key not in judgment_keys:
        errors.append(f"unknown judgment_key: {proposal.judgment_key}")
    if proposal.dimension not in DIMENSIONS:
        errors.append("dimension invalid")
    if not proposal.fact:
        errors.append("fact required")
    if not proposal.quote:
        errors.append("quote required")
    if not proposal.document_id:
        errors.append("document_id required")
    if not proposal.locator:
        errors.append("locator required")
    if proposal.proposed_anchor is not None and proposal.proposed_anchor not in range(0, 6):
        errors.append("proposed_anchor must be 0..5")
    if proposal.claim_scope not in {"unit", "group", "institution", "unknown"}:
        errors.append("claim_scope invalid")
    if proposal.support is Support.REBUTTAL and proposal.proposed_anchor not in (None, 0):
        errors.append("rebuttal claims must anchor at 0 or none")
    if proposal.support is Support.SUPPORT and proposal.proposed_anchor == 0:
        errors.append("support claims cannot anchor at 0")
    return errors


def claim_effective_date(claim: Claim, documents: Mapping[str, DocumentVersion]) -> str | None:
    doc = documents.get(claim.document_id)
    return doc.publish_date if doc else None


def entity_unit_matches(entity: Entity, unit: str | None) -> bool:
    """Loose but explicit unit comparison used by the verifier's scope check."""
    if not unit:
        return False
    candidates = [entity.primary_unit, entity.group_name]
    candidates.extend(entity.aliases)
    target = util.norm_for_match(unit)
    for cand in candidates:
        if not cand:
            continue
        normalized = util.norm_for_match(cand)
        if normalized and (normalized in target or target in normalized):
            return True
    return False


def opportunity_unit_matches(opp: Opportunity, unit: str | None) -> bool:
    if not unit:
        return False
    target = util.norm_for_match(unit)
    for cand in (opp.execution_unit, opp.buyer):
        if not cand:
            continue
        normalized = util.norm_for_match(cand)
        if normalized and (normalized in target or target in normalized):
            return True
    return False


def to_jsonable(obj: Any) -> Any:
    """Public wrapper used by report/store code."""
    return _dump(obj)


def enum_value(value: Any, cls=None) -> Any:
    if value is None:
        return None
    if isinstance(value, Enum):
        return value.value
    if cls is not None:
        return cls(str(value)).value
    return str(value)

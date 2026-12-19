"""Build a chronological browser timeline from public research events."""

import re
from sys import maxsize
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from queue import Empty, SimpleQueue
from urllib.parse import quote, unquote, urlsplit

from .domain import AccessLevel, DocType, reason_label
from .errors import ContractError
from .events import Event, EventType
from .util import complete_event_summary, norm_for_match, public_event_text

_MARKDOWN = re.compile(r"([\\\x60*_\[\]<>~|])")
_INTERNAL_REF = re.compile(r"\b(?:[CGPQS]-[A-Z0-9-]{3,}|(?:D|ED|QT|TO)-[a-f0-9]{8,}|[GS]_[A-Z][A-Z0-9_]+|Q\d{2}(?:-\d+)?)\b")
_INTERNAL_REF_LIST = re.compile(rf"{_INTERNAL_REF.pattern}(?:\s*[/／、,，;；]\s*{_INTERNAL_REF.pattern})*")
_ORPHANED_LABEL = r"(?:[/／](?:[ \t]+|(?=[:：]|$))|[:：、，,；;][ \t]*)+"
_LABEL_PREFIX = re.compile(rf"^{_ORPHANED_LABEL}")
_SAVED_ANALYSIS_BULLET = re.compile(r"(?m)^(-[ \t]+)([^\r\n]*)")
_DOI = re.compile(r"10\.\d{4,9}/[^\s?#&<>]+", re.IGNORECASE)
_HTTP_STATUS = re.compile(r"\bHTTP(?:\s+(?:Error|status))?\s+([45]\d{2})\b", re.IGNORECASE)
_SEARCH_TOOLS = {"search_papers", "search_records"}
SEARCH_STAGE_TITLE = "搜索文献与资料"
_LABELS = {"search": SEARCH_STAGE_TITLE, "verify": "回读与核验", "report": "生成报告"}
_MODEL_LABELS = {"planning": "模型规划", "reading": "模型回读", "evidence_decision": "模型证据决策",
                 "semantic_review": "模型语义核验", "evidence_review": "模型综合复核",
                 "retrieval_relevance": "模型相关性筛选"}
_RULE_FALLBACKS = {"planning": "rules_planning", "reading": "rules_reading", "evidence_decision": "rules_decision",
                   "semantic_review": "rules_review"}
_FALLBACK_LABELS = {"rules_planning": "已切换到规则规划", "rules_reading": "已切换到规则回读",
                    "rules_decision": "已切换到规则证据决策", "rules_review": "已切换到规则核验",
                    "kept_first_read": "已保留首次回读结果"}


def _plain(value: object) -> str:
    return _MARKDOWN.sub(r"\\\1", public_event_text(value, 280))


def clean_saved_analysis_markdown(markdown: str) -> str:
    """Render saved explanations without orphaned labels or clipped trailing clauses."""
    def clean_bullet(bullet: re.Match[str]) -> str:
        content = _LABEL_PREFIX.sub("", bullet[2], count=1)
        content = complete_event_summary(content, maxsize)
        return f"{bullet[1]}{content}" if content else ""

    return _SAVED_ANALYSIS_BULLET.sub(clean_bullet, markdown)


def _http_status(error: object) -> str:
    if isinstance(error, BaseException):
        status = getattr(error, "status", None)
        if type(status) is int and 400 <= status <= 599:
            return str(status)
        error = str(error)
    if isinstance(error, str) and (match := _HTTP_STATUS.search(error)):
        return match[1]
    return ""


def _link(raw: object) -> str:
    if not isinstance(raw, str) or not raw or any(ord(char) < 32 for char in raw):
        return ""
    raw = raw.strip()
    try:
        url = urlsplit(raw)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            return ""
    except ValueError:
        return ""
    return quote(raw, safe=":/?#[]@!$&'()*+,;=%")


@dataclass(frozen=True)
class ProgressStage:
    key: int
    title: str
    content: str
    active: bool


@dataclass(frozen=True)
class _ReportFailure:
    message: str


@dataclass
class _Stage:
    group: str
    model: bool = False
    analysis: dict[str, str] = field(default_factory=dict)
    in_progress: dict[tuple, str] = field(default_factory=dict)
    verification: dict[str, str] = field(default_factory=dict)
    questions: dict[str, str] = field(default_factory=dict)
    next_steps: dict[str, str] = field(default_factory=dict)
    outcomes: Counter[str] = field(default_factory=Counter)
    without_summary: Counter[str] = field(default_factory=Counter)
    fallbacks: dict[str, None] = field(default_factory=dict)
    rule_plan_count: int | None = None
    rule_read_count: int | None = None
    report_failure: str = ""
    results: list[tuple[str, tuple[int, bool]]] = field(default_factory=list)
    aliases: dict[str, int] = field(default_factory=dict)

    def snapshot(self, index: int, active: bool) -> ProgressStage:
        if self.group == "analysis":
            title = ("模型分析中" if active else "模型分析") if self.model else "研究分析"
            notices = [f"{notice} · {count} 次" for notice, count in self.outcomes.items()]
            notices.extend(_FALLBACK_LABELS[mode] for mode in self.fallbacks)
            if self.rule_plan_count is not None:
                notices.append(f"规则规划列出 {self.rule_plan_count} 项任务")
            if self.rule_read_count is not None:
                notices.append(f"规则回读给出 {self.rule_read_count} 条候选证据")
            notices.extend(f"{label}完成，暂无可展示的摘要 · {count} 次"
                           for label, count in self.without_summary.items())
            sections = [
                f"**{heading}**\n\n" + "\n".join(f"- {entry}" for entry in entries)
                for heading, entries in (
                    ("当前依据与判断", self.analysis.values()),
                    ("正在分析", dict.fromkeys(self.in_progress.values()) if active else ()),
                    ("原件核验结果", self.verification.values()),
                    ("尚待核实", self.questions.values()),
                    ("拟采取的行动", self.next_steps.values()),
                    ("运行状态", notices),
                ) if entries
            ]
            if not sections and self.model and not active:
                sections.append("- 当前阶段未记录模型完成结果")
            return ProgressStage(index, title, "\n\n".join(sections), active)
        entries = [self.report_failure] if self.report_failure else [caption for caption, _ in self.results]
        return ProgressStage(index, _LABELS[self.group], "\n".join(f"- {entry}" for entry in entries),
                             active and not self.report_failure)

    def put_result(self, hit: Mapping) -> None:
        url = _link(hit.get("url"))
        raw_title = public_event_text(hit.get("title"), 280)
        if not (raw_title or url):
            return
        title = _plain(raw_title) or _plain(urlsplit(url).hostname)
        caption = f"[{title}](<{url}>)" if url else title
        if url and urlsplit(url).path.lower().endswith(".pdf"):
            caption += " · PDF"
        paper = hit.get("type") == DocType.PAPER
        doi = _DOI.search(str(hit.get("doi") or "") or unquote(url)) if paper else None
        identities = [f"doi:{doi[0].lower().rstrip('.')}" if doi else "",
                      f"url:{url.split('#', 1)[0]}" if url else "",
                      f"title:{norm_for_match(raw_title)}" if raw_title and (paper or not url) else ""]
        identities = [identity for identity in identities if identity]
        try:
            rank = AccessLevel(hit.get("access")).rank
        except ValueError:
            rank = 0
        quality = (rank, bool(hit.get("document")))
        index = next((self.aliases[key] for key in identities if key in self.aliases), None)
        if index is None:
            index = len(self.results)
            self.results.append((caption, quality))
        elif quality > self.results[index][1]:
            self.results[index] = (caption, quality)
        for key in identities:
            self.aliases[key] = index


class ProgressLog:
    """Coalesce consecutive actions and route late results back to the initiating stage."""

    def __init__(self):
        self._pending: SimpleQueue[Event | str | _ReportFailure] = SimpleQueue()
        self._stages: list[_Stage] = []
        self._tools: dict[str, _Stage] = {}
        self._waiting: set[str] = set()
        self._models: dict[tuple, _Stage] = {}
        self._running = True
        self._shown: tuple[ProgressStage, ...] = ()

    def on_event(self, event: Event) -> None:
        if event.event_type is not EventType.MODEL_STREAM:
            self._pending.put(event)

    def reporting(self) -> None:
        self._pending.put("report")

    def reporting_failed(self, error: BaseException) -> None:
        status = _http_status(error) or _http_status(error.__cause__)
        if status == "429":
            message = "模型服务拒绝了报告生成请求（HTTP 429）。评估账本已保存，可单独重试生成报告。"
        elif status:
            message = f"报告生成未完成（HTTP {status}）。评估账本已保存，详情见本机服务日志。"
        elif isinstance(error, ContractError) and error.detail.get("phase") == "report_draft":
            message = "模型草稿的引用或格式未通过校验。评估账本已保存，可单独重试生成报告。"
        elif isinstance(error, ContractError) and error.detail.get("phase") == "report_evidence":
            message = "冻结证据或评分未通过追溯校验。评估账本已保存，详情见本机服务日志。"
        elif isinstance(error, ContractError) and error.detail.get("phase") == "report_publication":
            message = "详细报告已生成，导出校验未通过。评估账本已保存，详情见本机服务日志。"
        else:
            message = "报告生成或发布未完成。评估账本已保存，详情见本机服务日志。"
        self._pending.put(_ReportFailure(message))

    def _stage(self, group: str) -> _Stage:
        if not self._stages or self._stages[-1].group != group:
            self._stages.append(_Stage(group))
        return self._stages[-1]

    @staticmethod
    def _analysis_text(entries: dict[str, str], value: object, *, prefix: str = "") -> None:
        text = public_event_text(value, maxsize)
        if _INTERNAL_REF.search(text):
            text = _INTERNAL_REF_LIST.sub("", text)
            text = re.sub(r"[（(]\s*[至、/；,，\s-]*[）)]", "", text)
            text = re.sub(r"[/／]\d{2,}\b", "", text)
            text = re.sub(r"(?:基于观察|以补|把|覆盖)\s*(?:至|与)?\s*(?=[。，；：:\s]|的|$)", "", text)
            text = re.sub(r"[,，、;；:：]\s*(?=[）)])", "", text)
            text = re.sub(r"[ \t]{2,}", " ", text).strip(" ，")
            text = _LABEL_PREFIX.sub("", text, count=1)
        if key := norm_for_match(text):
            entries.setdefault(key, prefix + _MARKDOWN.sub(r"\\\1", text))

    def _apply(self, event: Event | str | _ReportFailure) -> None:
        if isinstance(event, _ReportFailure):
            self._stage("report").report_failure = event.message
            return
        if isinstance(event, str):
            self._stage(event)
            return
        data = event.payload
        model_key = (event.opportunity_id, event.task_id, data.get("kind"))
        match event.event_type:
            case EventType.MODEL_CALL_STARTED:
                stage = self._stage("analysis")
                stage.model = True
                self._models[model_key] = stage
                kind = data.get("kind")
                if kind or data.get("target_gap") or data.get("document_refs"):
                    label = _MODEL_LABELS.get(kind, "模型分析")
                    detail = public_event_text(data.get("target_gap"), 120).split("。", 1)[0]
                    refs = [
                        _INTERNAL_REF.sub("", public_event_text(ref, 80), count=1).strip()
                        for ref in (data.get("document_refs") or ())[:2]
                    ]
                    refs = [r for r in refs if r]
                    if refs:
                        text = f"正在执行{label}：{'、'.join(f'《{r}》' for r in refs)}"
                    elif detail:
                        text = f"正在执行{label}：{detail}"
                    else:
                        text = f"正在执行{label}……"
                    stage.in_progress[model_key] = _MARKDOWN.sub(r"\\\1", text)
            case EventType.MODEL_CALL_FINISHED | EventType.MODEL_CALL_CANCELLED:
                stage = self._models.get(model_key) or self._stage("analysis")
                stage.model = True
                stage.in_progress.pop(model_key, None)
                self._models[model_key] = stage
                self._model_outcome(stage, data, event.event_type is EventType.MODEL_CALL_CANCELLED)
            case EventType.LLM_FALLBACK:
                if (mode := data.get("impact")) in _FALLBACK_LABELS:
                    stage = self._models.get(model_key) or self._stage("analysis")
                    stage.fallbacks[mode] = None
            case EventType.PLAN_PROPOSED:
                self._plan(data)
            case EventType.EVIDENCE_DECISION:
                stage = self._stage("analysis")
                prefix = "规则决策 · " if data.get("method") == "rule" else ""
                reason = complete_event_summary(data.get("reason"), maxsize)
                self._analysis_text(stage.analysis, reason, prefix=prefix)
                self._analysis_text(stage.questions, data.get("question"))
                self._analysis_text(
                    stage.next_steps, complete_event_summary(data.get("expected_change"), maxsize),
                )
            case EventType.ROUND_PROGRESS:
                self._round_analysis(data)
            case EventType.TOOL_CALL_STARTED:
                tool = data.get("tool")
                stage = self._stage("search" if tool in _SEARCH_TOOLS else "verify")
                if event.task_id:
                    self._tools[event.task_id] = stage
                    self._waiting.add(event.task_id)
            case EventType.TOOL_HITS_RETURNED:
                if stage := self._tools.get(event.task_id or ""):
                    for hit in data.get("hits", ()):
                        stage.put_result(hit)
            case EventType.OBSERVATION | EventType.TOOL_ERROR:
                self._waiting.discard(event.task_id or "")
            case EventType.SEMANTIC_REVIEW:
                stage = self._models.get((event.opportunity_id, event.task_id, "semantic_review"))
                if stage and data.get("model_status") == "used":
                    counts = Counter(item.get("status") for item in data.get("findings", ()))
                    self._analysis_text(stage.analysis, f"语义复核保留 {counts['kept']} 条候选，"
                                        f"收窄 {counts['narrowed']} 条，转待核 {counts['withheld']} 条")
                    label = _MODEL_LABELS["semantic_review"]
                    if stage.without_summary[label] > 0:
                        stage.without_summary[label] -= 1
                        if not stage.without_summary[label]:
                            del stage.without_summary[label]
            case EventType.CLAIMS_VERIFIED:
                if reading := self._models.get((event.opportunity_id, event.task_id, "reading")):
                    self._verification(reading, data)
                current = self._stages[-1] if self._stages else None
                if not current or current.group != "search" or not any(
                        self._tools[task_id] is current for task_id in self._waiting):
                    self._stage("verify")
            case EventType.EVIDENCE_REVIEW:
                stage = self._models.get((event.opportunity_id, event.task_id, "evidence_review"))
                if stage:
                    self._verification(stage, data)
            case EventType.SCORE:
                self._stage("verify")

    def _verification(self, stage: _Stage, data: Mapping) -> None:
        proposed, accepted = data.get("proposed"), data.get("accepted")
        if isinstance(proposed, int) and isinstance(accepted, int):
            self._analysis_text(stage.verification, f"{proposed} 条候选提交核验，{accepted} 条通过")
        for code, count in (data.get("reason_counts") or {}).items():
            label = reason_label(code)
            if code != "OK_ACCEPTED" and label and label != code:
                self._analysis_text(stage.verification, f"{label} {count} 条")
        for fact in data.get("profile_findings") or ():
            self._analysis_text(stage.verification, fact)

    def _model_outcome(self, stage: _Stage, data: Mapping, cancelled: bool) -> None:
        kind = data.get("kind")
        label = _MODEL_LABELS.get(kind, "模型调用")
        summary = complete_event_summary(data.get("decision_summary"), maxsize)
        self._analysis_text(stage.analysis, summary)
        question = public_event_text(data.get("target_gap"), 240).split("。", 1)[0]
        error = data.get("error")
        count = data.get("actions")
        mode = (data.get("impact") or _RULE_FALLBACKS.get(kind)) if data.get("fallback") else None
        if kind == "reading" and not summary:
            titles = [title for ref in data.get("document_refs") or ()
                      if (title := _INTERNAL_REF.sub("", public_event_text(ref, 110), count=1).strip())]
            if titles and type(count) is int and not cancelled and (not error or mode == "rules_reading"):
                sources = "、".join(f"《{title}》" for title in titles[:2])
                if len(titles) > 2:
                    sources += f"等 {len(titles)} 份材料"
                reader = "规则回读" if mode == "rules_reading" else "回读"
                finding = f"提取了 {count} 条候选证据，待核验" if count else "未提取到能送交核验的候选证据"
                summary = f"{reader}{sources}，{finding}。"
                self._analysis_text(stage.analysis, summary)
        if cancelled:
            stage.outcomes[f"{label}已取消"] += 1
        elif error:
            status = _http_status(error)
            notice = "请求受限（HTTP 429）" if status == "429" else (
                f"未完成（HTTP {status}）" if status else "未完成")
            stage.outcomes[label + notice] += 1
        elif data.get("impact") == "planning_budget":
            stage.outcomes[f"{label}达到本次模型调用预算"] += 1
        elif not summary and not data.get("fallback"):
            if kind == "planning" and type(count) is int:
                self._analysis_text(
                    stage.analysis,
                    f"模型规划完成，生成 {count} 项后续行动。" if count else "模型规划完成，本轮无需新增行动。",
                )
            elif kind == "retrieval_relevance":
                self._analysis_text(stage.analysis, "模型相关性筛选已完成。")
            elif kind not in {"planning", "evidence_decision"}:
                stage.without_summary[label] += 1
        if not summary or not count:
            self._analysis_text(stage.questions, question)
        if mode in _FALLBACK_LABELS:
            stage.fallbacks[mode] = None
            if type(count) is int and count >= 0:
                if mode == "rules_reading":
                    stage.rule_read_count = (stage.rule_read_count or 0) + count
                elif mode == "rules_planning":
                    stage.rule_plan_count = count

    def _plan(self, data: Mapping) -> None:
        stage = self._stage("analysis")
        summary = complete_event_summary(data.get("decision_summary"), maxsize)
        self._analysis_text(stage.analysis, summary)
        context = data.get("context") or {}
        documents, accepted = context.get("documents"), context.get("claims_accepted")
        if type(documents) is int and type(accepted) is int:
            self._analysis_text(stage.analysis, f"规划时已登记 {documents} 份材料，累计有 {accepted} 条事实通过核验")
        actions = data.get("actions", ())
        if "rules_planning" in stage.fallbacks:
            stage.rule_plan_count = len(actions)
        for action in actions:
            self._analysis_text(
                stage.analysis, complete_event_summary(action.get("decision_summary"), maxsize),
            )
            if action.get("action") in ("search", "read") or "rules_planning" in stage.fallbacks:
                self._analysis_text(stage.next_steps, action.get("target_gap"))

    def _round_analysis(self, data: Mapping) -> None:
        stage = self._stage("analysis")
        round_index, accepted, leads = data.get("round_index"), data.get("accepted_delta"), data.get("new_leads")
        if type(round_index) is int and type(accepted) is int and type(leads) is int:
            self._analysis_text(stage.analysis, f"第 {round_index + 1} 轮新增 {leads} 条候选线索，"
                                f"本轮新增入账事实 {accepted} 条")
        for gap in (data.get("research_review") or ())[:2]:
            question = gap.get("question")
            self._analysis_text(stage.questions, question)
            attempts = gap.get("attempts") or ()
            checked = next((a for a in attempts if a.get("state") in
                            {"original_without_matching_evidence", "accepted_evidence_gap_open"}), None)
            attempt = checked or (attempts[0] if attempts else {})
            self._analysis_text(stage.next_steps, attempt.get("next_evidence"), prefix="可补查 · ")

    def changes(self, *, running: bool = True) -> tuple[ProgressStage, ...] | None:
        changed = running != self._running
        self._running = running
        while True:
            try:
                entry = self._pending.get_nowait()
            except Empty:
                break
            changed = True
            self._apply(entry)
        if not changed:
            return None
        last = len(self._stages) - 1
        snapshot = tuple(stage.snapshot(i, running and i == last)
                         for i, stage in enumerate(self._stages))
        if snapshot == self._shown:
            return None
        self._shown = snapshot
        return snapshot


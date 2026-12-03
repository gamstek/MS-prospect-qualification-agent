"""Render append-only progress to stderr without blocking the research loop."""

from __future__ import annotations

import datetime as _dt
import os
from collections import deque
import sys
import threading
import time
from typing import Any, Mapping, TextIO

from .domain import ObsStatus, RC, reason_label
from .events import Event, EventBus, EventType
from .util import public_event_text as _brief

_LABELS: dict[EventType, str] = {
    EventType.RUN_CREATED: "批次创建",
    EventType.BATCH_START: "批次开始",
    EventType.BATCH_END: "研究结束",
    EventType.OPPORTUNITY_START: "机会开始",
    EventType.OPPORTUNITY_ERROR: "机会异常",
    EventType.RUN_CANCELLED: "研究中止",
    EventType.RANKING_ERROR: "排序异常",
    EventType.RESUME_RECOVERY: "续跑恢复",
    EventType.STAGE_TRANSITION: "阶段",
    EventType.PLAN_REJECTED: "规划拒绝",
    EventType.PLAN_COVERAGE_MERGED: "补齐首轮覆盖",
    EventType.QUERY_SANITIZED: "修正查询",
    EventType.CARD_RETRY_PLANNED: "安排重试",
    EventType.FOLLOWUP_QUERY_PLANNED: "安排补查",
    EventType.EVIDENCE_FOLLOWUP_RESULT: "原件补查结果",
    EventType.EVIDENCE_DECISION_RESULT: "决策核验结果",
    EventType.SEMANTIC_REVIEW: "语义复核",
    EventType.PROCUREMENT_FOLLOWUP_PLANNED: "生成同标包复核",
    EventType.REVIEW_REQUESTED: "请求复核",
    EventType.LLM_FALLBACK: "模型回退",
    EventType.AGENT_FALLBACK: "Agent 回退",
    EventType.MODEL_CALL_STARTED: "等待模型",
    EventType.MODEL_STREAM: "模型接收进度",
    EventType.MODEL_CALL_FINISHED: "模型调用完成",
    EventType.MODEL_CALL_CANCELLED: "模型调用取消",
    EventType.MODEL_BUDGET_EXCEEDED: "模型预算耗尽",
    EventType.TOOL_CALL_STARTED: "工具调用",
    EventType.TOOL_ERROR: "工具错误",
    EventType.OBSERVATION: "观察",
    EventType.OBSERVATION_RECOVERED: "观察恢复",
    EventType.READ_PLANNED: "读原件",
    EventType.SOURCE_CIRCUIT_SKIPPED: "来源熔断跳过",
    EventType.CLAIMS_VERIFIED: "核验",
    EventType.CLAIM_SUBMIT_DENIED: "事实提交被拒",
    EventType.CONFLICT: "冲突",
    EventType.CONFLICT_RESOLVED: "冲突已裁决",
    EventType.WINDOW_EVENT: "窗口事件",
    EventType.WINDOW_EVENT_UNMATCHED: "窗口事件未匹配",
    EventType.WINDOW_AMBIGUOUS: "窗口待核",
    EventType.WINDOW_DEADLINE: "窗口截止日",
    EventType.FOLLOWUP_OPPORTUNITY: "后续机会",
    EventType.SITE_OPPORTUNITY: "发现执行基地",
    EventType.BUDGET_PROJECT_DISCOVERED: "识别有原件的独立工程",
    EventType.PROCUREMENT_LOT_DISCOVERED: "识别独立采购标包",
    EventType.GAPS: "缺口",
    EventType.GAP_ERROR: "缺口异常",
    EventType.ROUND_PROGRESS: "补查进展",
    EventType.EVALUATE_ERROR: "评分异常",
    EventType.TIER_ERROR: "分档异常",
    EventType.SCORE: "评分",
    EventType.REPORTS_RENDERED: "报告完成",
    EventType.RETENTION_APPLIED: "留存清理",
}

_DEFAULT_HIDDEN = {
    EventType.OPPORTUNITY_START,
    EventType.TOOL_HITS_RETURNED,
    EventType.WINDOW_EVENT_UNMATCHED,
    EventType.RETENTION_APPLIED,
}
_MODEL_END = {EventType.MODEL_CALL_FINISHED, EventType.MODEL_CALL_CANCELLED}
_MODEL_LABELS = {
    "planning": "规划", "reading": "读原件", "evidence_decision": "补查决策", "semantic_review": "语义复核",
}
_IMPACTS = {
    "rules_planning": "改用规则规划",
    "rules_reading": "改用规则提取，结果仍须核验",
    "kept_first_read": "补读未完成，保留首读结果供核验",
    "supplement_budget": "补读预算耗尽，保留首读结果供核验",
    "rules_decision": "改用规则选择补查动作",
    "rules_review": "保留规则语义复核，提议仍须核验",
    "no_reading_proposals": "本次模型阅读未产生提议，仍可核验规则提取项",
    "planning_budget": "本轮不再派发新的规划动作",
    "planning_failed": "当前机会的规划未完成",
}
_ERROR_IMPACTS = {
    EventType.TOOL_ERROR: "当前工具任务失败，继续其他任务",
    EventType.OPPORTUNITY_ERROR: "当前机会保留已有进度，继续其他机会",
    EventType.RANKING_ERROR: "保留已冻结评分，排序未完成",
    EventType.GAP_ERROR: "本次未生成缺口清单",
    EventType.EVALUATE_ERROR: "本次未生成评分",
    EventType.TIER_ERROR: "本次评分未分档",
}
_ACTION_LABELS = {"search": "检索", "read": "读原件", "finish": "结束", "request_review": "人工复核"}
_ModelKey = tuple[str, str | None, str | None, str]


def _text(value: Any, limit: int = 220) -> str:
    return _brief(str(value), limit) if value is not None else ""


def _reason(value: Any) -> str:
    code = _text(value, 80)
    label = reason_label(code.split(":", 1)[0])
    return f"{label}（{code}）" if label and label != code else code


def _values(value: Any, *, width: int = 100, count: int | None = None) -> str:
    if isinstance(value, str):
        return _brief(value, width)
    if not isinstance(value, (list, tuple)):
        return ""
    labels = [_brief(item, width) for item in value[:count]]
    return "、".join(label for label in labels if label)


def _rows(payload: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    items = payload.get(key)
    return [row for row in items if isinstance(row, Mapping)] if isinstance(items, (list, tuple)) else []


def _scope(event: Event) -> str:
    return " ".join(f"{label}={_text(value)}" for label, value in
                    (("opp", event.opportunity_id), ("task", event.task_id)) if value)


def _model_key(event: Event) -> _ModelKey:
    return event.run_id, event.opportunity_id, event.task_id, event.payload.get("kind") or "planning"


def _model_label(payload: Mapping[str, Any]) -> str:
    return _MODEL_LABELS.get(payload.get("kind"), "规划")


def _field(label: str, value: str) -> str:
    return f"  {label}{'  ' if len(label) >= 3 else '    '}{value}"


def _join(*parts: str) -> str:
    return " ｜ ".join(filter(None, parts))


class StdoutPrinter:
    """Write event blocks and CLI status lines from one background thread."""

    def __init__(self, bus: EventBus, *, stream: TextIO | None = None,
                 include_all: bool = False, max_queue: int = 4096,
                 heartbeat_seconds: float = 5.0) -> None:
        self.bus = bus
        self.stream = stream if stream is not None else sys.stderr
        self.include_all = include_all
        self.heartbeat_seconds = max(0.05, float(heartbeat_seconds))
        self._max_queue = max_queue
        self._events: deque[tuple[Event, str, float] | str | threading.Event] = deque()
        self._snapshots: dict[_ModelKey, Event | None] = {}
        self._thread: threading.Thread | None = None
        self._unsubscribe = None
        self._subscription: object | None = None
        self._dropped = 0
        self._closing = False
        self._muted = False
        self._ready = threading.Condition()

    def start(self) -> "StdoutPrinter":
        with self._ready:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._closing = self._muted = False
            subscription = self._subscription = object()
            self._unsubscribe = self.bus.subscribe(lambda event: self._on_event(subscription, event))
            self._thread = threading.Thread(target=self._write_progress, name="mca-progress", daemon=True)
            self._thread.start()
        return self

    def detach(self) -> None:
        """Unsubscribe from research events and keep queued displays in order."""
        with self._ready:
            unsubscribe, self._unsubscribe = self._unsubscribe, None
            self._subscription = None  # A publisher may already have copied the callback.
            self._snapshots.clear()
            if self._dropped and not self._muted:
                self._events.append(
                    f"[mca] 终端进度过载，省略 {self._dropped} 条展示。完整记录可查看 SQLite 审计。")
            self._dropped = 0
            self._ready.notify_all()
        if unsubscribe is not None:
            unsubscribe()

    def flush(self, *, timeout: float = 2.0) -> None:
        """Give earlier displays a bounded time to reach the progress stream."""
        drained = threading.Event()
        if self._enqueue(drained) and not drained.wait(timeout):
            with self._ready:
                self._mute()

    def stop(self, *, timeout: float = 2.0) -> None:
        self.detach()
        with self._ready:
            thread = self._thread
            self._closing = True
            wait = 0.0 if self._muted else timeout
            self._ready.notify_all()
        if thread is None:
            return
        thread.join(timeout=wait)
        with self._ready:
            if self._thread is thread:
                if thread.is_alive():
                    self._mute()
                else:
                    self._thread = None

    def _mute(self) -> None:
        self._muted = True
        self._events.clear()
        self._snapshots.clear()
        self._ready.notify_all()

    def _enqueue(self, entry: str | threading.Event) -> bool:
        with self._ready:
            if self._thread is None or self._closing or self._muted:
                return False
            self._events.append(entry)
            self._ready.notify()
            return True

    def _on_event(self, subscription: object, event: Event) -> None:
        kind = event.event_type
        if not self.include_all and kind in _DEFAULT_HIDDEN:
            return
        with self._ready:
            if self._subscription is not subscription or self._muted:
                return
            if kind is EventType.MODEL_STREAM:
                # Counters are snapshots, not deltas; a retry can reset them.
                key = _model_key(event)
                if key in self._snapshots:
                    self._snapshots[key] = event
                return
            if kind is EventType.MODEL_CALL_STARTED:
                self._snapshots[_model_key(event)] = None
            elif kind in _MODEL_END:
                self._snapshots.pop(_model_key(event), None)
            elif kind in (EventType.OPPORTUNITY_ERROR, EventType.BATCH_END):
                for key in tuple(self._snapshots):
                    if key[0] == event.run_id and (kind is EventType.BATCH_END or key[1] == event.opportunity_id):
                        del self._snapshots[key]
            if 0 < self._max_queue <= len(self._events):
                self._dropped += 1
                return
            self._events.append((event, _dt.datetime.now().strftime("%H:%M:%S"), time.monotonic()))
            self._ready.notify()

    def _write_progress(self) -> None:
        if self.stream is not sys.__stderr__:
            self._run(self.stream)
            return
        # Keep a blocked write off the interpreter's stderr buffer, which is
        # flushed during shutdown even after the progress thread times out.
        try:
            with os.fdopen(os.dup(self.stream.fileno()), "w", buffering=1,
                           encoding=self.stream.encoding, errors=self.stream.errors) as stream:
                self._run(stream)
        except (OSError, ValueError):
            with self._ready:
                self._mute()

    def _run(self, stream: TextIO) -> None:
        waiting: dict[_ModelKey, tuple[Event, float]] = {}
        last_shown: dict[_ModelKey, tuple[int, int]] = {}
        next_tick = time.monotonic() + self.heartbeat_seconds
        while True:
            with self._ready:
                while not self._closing and not self._events:
                    if self._subscription is None or self._muted:
                        self._ready.wait()
                        continue
                    remaining = next_tick - time.monotonic()
                    if remaining <= 0:
                        break
                    self._ready.wait(remaining)
                if self._events:
                    entry = self._events.popleft()
                elif self._closing:
                    return
                else:
                    entry = None
                    snapshots = self._snapshots.copy()
            if isinstance(entry, threading.Event):
                entry.set()
                continue
            if isinstance(entry, str):
                self._write(stream, entry)
                continue
            if entry is not None:
                event, stamp, received_at = entry
                if event.event_type is EventType.MODEL_CALL_STARTED:
                    key = _model_key(event)
                    waiting[key] = (event, received_at)
                    last_shown.pop(key, None)
                self._write(stream, self.format_event(event, stamp=stamp))
                continue
            now = time.monotonic()
            next_tick = now + self.heartbeat_seconds
            stamp = _dt.datetime.now().strftime("%H:%M:%S")
            for key in tuple(waiting):
                if key not in snapshots:
                    del waiting[key]
                    last_shown.pop(key, None)
                    continue
                started, received_at = waiting[key]
                elapsed = now - received_at
                if elapsed < self.heartbeat_seconds:
                    next_tick = min(next_tick, received_at + self.heartbeat_seconds)
                    continue
                if snapshot := snapshots[key]:
                    counts = (snapshot.payload.get("frames", 0), snapshot.payload.get("characters", 0))
                    if counts != last_shown.get(key):
                        self._write(stream, self.format_event(snapshot, stamp=stamp))
                        last_shown[key] = counts
                        continue
                self._write(stream, f"[{stamp}] 等待模型 · {_model_label(started.payload)}"
                            f"仍在等待（{int(elapsed)}s） {_scope(started)}".rstrip())

    def write_status(self, label: str, detail: str = "") -> None:
        """Append a CLI status after any queued research displays."""
        stamp = _dt.datetime.now().strftime("%H:%M:%S")
        self._enqueue(f"[{stamp}] {label}" + (f" · {_brief(detail, 500)}" if detail else ""))

    @staticmethod
    def _write(stream: TextIO, block: str) -> None:
        try:
            stream.write(block + "\n")
            stream.flush()
        except Exception:
            pass

    @staticmethod
    def _local_stamp(created_at: str) -> str:
        try:
            parsed = _dt.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_dt.timezone.utc)
            return parsed.astimezone().strftime("%H:%M:%S")
        except (AttributeError, ValueError, OverflowError):
            return "--:--:--"

    @staticmethod
    def format_event(event: Event, *, stamp: str | None = None) -> str:
        stamp = stamp or StdoutPrinter._local_stamp(event.created_at)
        kind, payload = event.event_type, event.payload
        lines: list[str] = []
        if kind is EventType.PLAN_PROPOSED:
            index = payload.get("round_index")
            actions = _rows(payload, "actions")
            label = f"Agent 决策 · 第 {index + 1} 轮规划" if isinstance(index, int) else "Agent 决策 · 规划"
            detail = f"拟执行 {len(actions)} 项"
            if summary := _brief(payload.get("decision_summary"), sys.maxsize):
                lines.append(_field("摘要", summary))
            for action in actions:
                action_kind = _text(action.get("action"), 30)
                step = _ACTION_LABELS.get(action_kind, action_kind or "行动")
                card = _text(action.get("card_id"), 40)
                lines.append(_field("拟查", " · ".join(filter(None, (card or step, _brief(action.get("target_gap"), 240))))))
                if summary := _brief(action.get("decision_summary"), sys.maxsize):
                    lines.append(_field("依据", summary))
                lines.append(_field("下一步", " · ".join(filter(None, (step, _text(action.get("tool"), 60))))))
                if retry := _brief(action.get("retry_hint"), 240):
                    lines.append(_field("重试条件", retry))
                if stop := _reason(action.get("stop_reason")):
                    lines.append(_field("拟停止", stop))
        elif kind is EventType.EVIDENCE_DECISION:
            label, detail = "Agent 决策 · 补查", _text(payload.get("decision_id"))
            for field, value in (("待核", _brief(payload.get("question"), 240)),
                                 ("缘由", _brief(payload.get("reason"), sys.maxsize)),
                                 ("依据", _values(payload.get("evidence_ids"))),
                                 ("预期", _brief(payload.get("expected_change"), sys.maxsize)),
                                 ("停止条件", _brief(payload.get("stop_if"), sys.maxsize))):
                if value:
                    lines.append(_field(field, value))
            comparison = payload.get("comparison")
            if isinstance(comparison, Mapping):
                for field, value in (("待区分的解释", _values(comparison.get("hypotheses"), width=155)),
                                     ("核对原件", _brief(comparison.get("discriminator"), 180)),
                                     ("若取得证据", _brief(comparison.get("if_present"), 180)),
                                     ("若证据相冲突", _brief(comparison.get("if_conflicting"), 180)),
                                     ("已核依据", _values(comparison.get("claim_ids")))):
                    if value:
                        lines.append(_field(field, value))
            for selected in _rows(payload, "selected"):
                action = _text(selected.get("card_id") or selected.get("option_id") or "原件")
                lines.append(_field("下一步", _join(action, _brief(selected.get("question"), 240))))
        elif kind is EventType.MODEL_CALL_FINISHED and payload.get("kind") == "reading":
            label, detail = "原件阅读", _details(kind, payload)
            for ref in payload.get("document_refs") or ():
                lines.append(_field("原件", _brief(ref, 240)))
            if summary := _brief(payload.get("decision_summary"), sys.maxsize):
                lines.append(_field("发现", summary))
            if question := _brief(payload.get("target_gap"), 240):
                lines.append(_field("待核", question))
            for missing in _rows(payload, "missing_fields"):
                lines.append(_field("待核", " ".join(filter(None, (
                    _text(missing.get("document_id")), _brief(missing.get("field"), 140),
                    _brief(missing.get("reason"), 240))))))
            if sections := _values(payload.get("section_refs"), width=160):
                lines.append(_field("已读", sections))
            if leads := _values(payload.get("lead_labels"), width=160):
                lines.append(_field("线索", leads))
        else:
            label, detail = _LABELS.get(kind, kind.value), _details(kind, payload)
        head = f"[{stamp}] {label}" + (f" · {detail}" if detail else "")
        if scope := _scope(event):
            head += f"  [{scope}]"
        return "\n".join((head, *lines))

    def __enter__(self) -> "StdoutPrinter":
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


def _details(event_type: EventType, payload: Mapping[str, Any]) -> str:
    def pick(*keys: str) -> list[str]:
        return [f"{key}={_text(payload[key], 120)}" for key in keys if payload.get(key) is not None]

    if event_type is EventType.BATCH_START:
        return " ".join(pick("cutoff_date", "tracks"))
    if event_type is EventType.BATCH_END:
        if payload.get("cancelled"):
            return "取消，未完成的机会可续跑"
        return " ".join(pick("status", "opportunities", "claims_accepted"))
    if event_type is EventType.STAGE_TRANSITION:
        return f"{_text(payload.get('from'))} -> {_text(payload.get('to'))}"
    if event_type is EventType.PLAN_REJECTED:
        rejected = _rows(payload, "rejected")
        parts = [f"{len(rejected)} 条被拒"]
        for action in rejected[:4]:
            name = _text(action.get("card_id") or action.get("action"))
            reasons = [_reason(error) for error in (action.get("errors") or ())[:2]]
            parts.append(" · ".join((name, *reasons)))
        return _join(*parts)
    if event_type is EventType.PLAN_COVERAGE_MERGED:
        return " ".join(pick("added", "deferred_to_followup"))
    if event_type is EventType.QUERY_SANITIZED:
        return " ".join(pick("card_id", "tags", "after"))
    if event_type is EventType.CARD_RETRY_PLANNED:
        return " ".join(pick("card_id", "attempt", "retry_of", "hint"))
    if event_type in (EventType.FOLLOWUP_QUERY_PLANNED, EventType.PROCUREMENT_FOLLOWUP_PLANNED):
        parts = ["末轮补查"] if payload.get("final_round") else []
        return " ".join(parts + pick("card_id", "target_gap", "buyer", "project_ref",
                                     "project_title", "sources", "query", "document_id"))
    if event_type is EventType.EVIDENCE_FOLLOWUP_RESULT:
        return " ".join(pick("search_task_id", "document_id", "documents", "status", "accepted", "reason"))
    if event_type is EventType.EVIDENCE_DECISION_RESULT:
        facts = [" ".join(filter(None, (_text(row.get("claim_id")), _text(row.get("document_id")),
                                         _brief(row.get("fact"), 100))))
                 for row in _rows(payload, "accepted")[:2]]
        return _join(*pick("card_id", "requests"), _brief(payload.get("outcome")),
                     *facts, _reason(payload.get("stop_reason")))
    if event_type is EventType.SEMANTIC_REVIEW:
        changed = [f"{_text(row.get('judgment_key'))} {_brief(row.get('reason'), 74)}"
                   for row in _rows(payload, "findings") if row.get("status") in {"narrowed", "withheld"}]
        return _join(*pick("narrowed", "withheld", "model_status"), *changed[:2])
    if event_type is EventType.MODEL_CALL_STARTED:
        return _model_label(payload)
    if event_type is EventType.MODEL_BUDGET_EXCEEDED:
        return _join("不再发起超出额度的模型请求", *pick("used", "limit"))
    if event_type is EventType.MODEL_STREAM:
        return (f"{_model_label(payload)}，已接收 {_text(payload.get('frames', 0), 20)} 帧，"
                f"{_text(payload.get('characters', 0), 20)} 字符")
    if event_type is EventType.MODEL_CALL_FINISHED:
        parts = [] if payload.get("kind") == "reading" else [_model_label(payload)]
        if payload.get("duration_ms") is not None:
            parts.append(f"{_text(payload['duration_ms'])} ms")
        if payload.get("actions") is not None:
            parts.append(f"提议 {_text(payload['actions'])} 项")
        if "article_passages" in payload:
            parts.append(f"原文 {_text(payload['article_passages'])} 段，本地补读 {_text(payload.get('additional_reads', 0))} 次")
        if payload.get("error") and not payload.get("fallback"):
            parts.append("调用异常")
        if not payload.get("fallback") and (impact := _IMPACTS.get(payload.get("impact"))):
            parts.append(impact)
        return _join(*parts)
    if event_type is EventType.MODEL_CALL_CANCELLED:
        return _join(_model_label(payload), "停止当前调用", _brief(payload.get("reason")))
    if event_type is EventType.TOOL_CALL_STARTED:
        return _join(_text(payload.get("card_id")), _text(payload.get("tool")), _values(payload.get("sources")),
                     _brief(payload.get("query"), 80))
    if event_type in _ERROR_IMPACTS:
        return _join(_text(payload.get("tool")), _text(payload.get("error_type")), _ERROR_IMPACTS[event_type])
    if event_type is EventType.SOURCE_CIRCUIT_SKIPPED:
        return _join(_values(payload.get("sources")), "当前任务跳过暂不可用的来源")
    if event_type is EventType.OBSERVATION:
        status = _text(payload.get("status"))
        try:
            status = ObsStatus(status).value_cn
        except ValueError:
            pass
        documents = payload.get("documents") or ()
        original = f"原件 {len(documents)} 份" if documents else ""
        if ids := _values(documents, count=3):
            original += f"（{ids}{' 等' if len(documents) > 3 else ''}）"
        sources = payload.get("per_source")
        source_states = "、".join(
            f"{_text(source, 40)} {_text(state.get('status'), 40)}({_text(state.get('count', 0), 20)})"
            for source, state in sources.items() if isinstance(state, Mapping)
        ) if isinstance(sources, Mapping) else ""
        return _join(status, _text(payload.get("tool")), f"结果 {_text(payload.get('items', 0))} 条",
                     original, "逐源 " + source_states if source_states else "", _reason(payload.get("stop_reason")))
    if event_type is EventType.OBSERVATION_RECOVERED:
        return _join("恢复未读原件", _values(payload.get("documents")), *pick("claims_inserted"))
    if event_type is EventType.READ_PLANNED:
        return _join("拟读", _text(payload.get("source_id")), _brief(payload.get("title")),
                     _brief(payload.get("target_gap")), _text(payload.get("origin_document_id")))
    if event_type is EventType.CLAIMS_VERIFIED:
        raw_counts = payload.get("reason_counts")
        counts = raw_counts if isinstance(raw_counts, Mapping) else {}
        codes = [code for code in (payload.get("reason_codes") or counts)
                 if code not in (RC.OK_ACCEPTED, RC.OK_ACCEPTED_WITH_REVIEW)]
        reasons = [_reason(code) + (f" ×{_text(counts[code])}" if code in counts else "") for code in codes[:4]]
        refs = [f"{_text(row.get('claim_id'))}（{_text(row.get('document_id'))}）"
                for row in _rows(payload, "accepted_claims") if row.get("claim_id")]
        accepted = f"已接纳 {len(refs)} 条：" + "、".join(refs) if refs else ""
        if not refs and payload.get("accepted") and "accepted_claims" in payload:
            accepted = "无新增落账"
        return _join(f"提议 {_text(payload.get('proposed', 0))} 条，通过 {_text(payload.get('accepted', 0))} 条",
                     accepted, "待核或驳回 " + "、".join(reasons) if reasons else "")
    if event_type is EventType.ROUND_PROGRESS:
        index = payload.get("round_index")
        number = index + 1 if isinstance(index, int) else "—"
        progress = ""
        if "relevant_new_leads" in payload:
            advanced = len(payload.get("improved_dimensions", ())) + len(payload.get("passed_steps", ()))
            progress = (f"关键判断推进 {advanced} 项，"
                        f"可用补证线索 {_text(payload['relevant_new_leads'])} 条，")
        return (f"第 {number} 轮，已核事实净增 {_text(payload.get('accepted_delta', 0))} 条，"
                f"新线索 {_text(payload.get('new_leads', 0))} 条，"
                f"{progress}"
                f"连续无进展 {_text(payload.get('stale_rounds', 0))}/{_text(payload.get('no_new_fact_limit', '—'))} 轮")
    if event_type is EventType.CONFLICT:
        return " ".join(pick("judgment_key", "claim_ids"))
    if event_type is EventType.SCORE:
        parts = pick("s", "tier", "coverage", "confidence", "complete",
                     "rounds", "requests_used", "model_calls_used")
        if reason := _reason(payload.get("stop_reason")):
            parts.append(f"本轮结束 · {reason}")
        return " ".join(parts)
    if event_type in (EventType.WINDOW_EVENT, EventType.WINDOW_DEADLINE):
        return " ".join(pick("from", "to", "window_deadline", "claim_id"))
    if event_type is EventType.LLM_FALLBACK:
        return _join(_model_label(payload), _IMPACTS.get(payload.get("impact"), "用当前可用的结果继续"))
    if event_type is EventType.AGENT_FALLBACK:
        return _join("改用规则 Agent", _brief(payload.get("reason")))
    if event_type in (EventType.GAPS, EventType.REPORTS_RENDERED, EventType.RESUME_RECOVERY,
                      EventType.RUN_CANCELLED, EventType.CLAIM_SUBMIT_DENIED):
        return " ".join(pick("reason", "gap_ids", "snapshot_id", "files", "phase", "requeued"))
    if event_type is EventType.CONFLICT_RESOLVED:
        return " ".join(pick("conflict_id", "reviewer", "reason"))
    return ""


__all__ = ["StdoutPrinter"]

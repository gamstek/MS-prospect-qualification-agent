"""Build a chronological browser timeline from public research events."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from queue import Empty, SimpleQueue
from urllib.parse import quote, unquote, urlsplit

from .domain import AccessLevel, DocType
from .events import Event, EventType
from .util import norm_for_match, public_event_text

_MARKDOWN = re.compile(r"([\\\x60*_\[\]<>~|])")
_INTERNAL_REF = re.compile(r"\b(?:[CGPQS]-[A-Z0-9-]{3,}|[GS]_[A-Z][A-Z0-9_]+|Q\d{2}(?:-\d+)?)\b")
_DOI = re.compile(r"10\.\d{4,9}/[^\s?#&<>]+", re.IGNORECASE)
_SEARCH_TOOLS = {"search_papers", "search_records"}
_LABELS = {"search": "检索公开资料", "verify": "回读与核验", "report": "生成报告"}


def _plain(value: object) -> str:
    return _MARKDOWN.sub(r"\\\1", public_event_text(value, 280))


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


@dataclass
class _Stage:
    group: str
    model: bool = False
    papers: bool = False
    analysis: dict[str, str] = field(default_factory=dict)
    results: list[tuple[str, tuple[int, bool]]] = field(default_factory=list)
    aliases: dict[str, int] = field(default_factory=dict)

    def snapshot(self, index: int, active: bool) -> ProgressStage:
        if self.group == "analysis":
            title = ("模型分析中" if active else "模型分析") if self.model else "研究分析"
            entries = self.analysis.values()
        else:
            title = "搜索文献与资料" if self.group == "search" and self.papers else _LABELS[self.group]
            entries = (caption for caption, _ in self.results)
        return ProgressStage(index, title, "\n".join(f"- {entry}" for entry in entries), active)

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
        self._pending: SimpleQueue[Event | str] = SimpleQueue()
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

    def _stage(self, group: str) -> _Stage:
        if not self._stages or self._stages[-1].group != group:
            self._stages.append(_Stage(group))
        return self._stages[-1]

    def _analysis_text(self, value: object, fallback: object = "", *, stage: _Stage | None = None) -> None:
        text = public_event_text(value, 240).split("此项预计新增权重", 1)[0].rstrip(" ，。")
        if _INTERNAL_REF.search(text):
            text = public_event_text(fallback, 180) or _INTERNAL_REF.sub("", text)
            text = re.sub(r"[（(]\s*[至、/；,，\s-]*[）)]", "", text)
            text = _INTERNAL_REF.sub("", text).rstrip(" ，。")
        if key := norm_for_match(text):
            (stage or self._stage("analysis")).analysis.setdefault(key, _plain(text))

    def _apply(self, event: Event | str) -> None:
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
            case EventType.MODEL_CALL_FINISHED | EventType.MODEL_CALL_CANCELLED:
                self._analysis_text(data.get("decision_summary"), data.get("target_gap"),
                                    stage=self._models.pop(model_key, None))
            case EventType.PLAN_PROPOSED:
                self._analysis_text(data.get("decision_summary"))
                for action in data.get("actions", ()):
                    self._analysis_text(action.get("decision_summary"), action.get("target_gap"))
            case EventType.EVIDENCE_DECISION:
                self._analysis_text(data.get("reason") or data.get("question"), data.get("question"))
            case EventType.TOOL_CALL_STARTED:
                tool = data.get("tool")
                stage = self._stage("search" if tool in _SEARCH_TOOLS else "verify")
                stage.papers |= tool == "search_papers"
                if event.task_id:
                    self._tools[event.task_id] = stage
                    self._waiting.add(event.task_id)
            case EventType.TOOL_HITS_RETURNED:
                if stage := self._tools.get(event.task_id or ""):
                    for hit in data.get("hits", ()):
                        stage.put_result(hit)
            case EventType.OBSERVATION | EventType.TOOL_ERROR:
                self._waiting.discard(event.task_id or "")
            case EventType.CLAIMS_VERIFIED:
                current = self._stages[-1] if self._stages else None
                if not current or current.group != "search" or not any(
                        self._tools[task_id] is current for task_id in self._waiting):
                    self._stage("verify")
            case EventType.SCORE:
                self._stage("verify")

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


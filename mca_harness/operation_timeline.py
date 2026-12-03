"""Extract dated events from batch records without creating scoring claims."""

import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass

from . import util


STAGE_LABELS = {
    "prep": "制备完成",
    "handover": "交样",
    "start": "开始测量",
    "measure": "测量完成",
    "signoff": "结果可用",
}
_LABELS = {
    "prep": r"制备完成|制样完成|出样",
    "handover": r"交样|送达|送样|收样|接样|交接",
    "start": r"开始测量|测量开始|开始测试|测试开始|上机",
    "measure": r"测量完成|测试完成|完成测试|完成测量|测完",
    "signoff": r"结果可用|数据可用|结果回传|数据回传|报告交付|报告出具|签核",
}
_TIME_LABEL = r"(?:日期|时间|时点)?"
_DATE = (r"(?P<year>20\d{2})[-/.年](?P<month>\d{1,2})[-/.月](?P<day>\d{1,2})日?"
         r"(?:[ T](?P<clock>\d{1,2}:\d{2})(?::\d{2})?)?")
_BATCH_ID = r"(?=[A-Za-z0-9_.-]*\d)[A-Za-z0-9][A-Za-z0-9_.-]{1,39}"
_BATCH = re.compile(rf"(?:批次编号|批次号|样品批号|批号|批次|Batch(?:\s+ID)?)\s*[:=#]?\s*({_BATCH_ID})(?![\w.-])", re.I)
_BATCH_HEADER = re.compile(r"批次(?:编号|号)?|样品批号|批号|Batch(?:\s+ID)?", re.I)
_TEMPLATE = re.compile(r"示例|样例|模板|填写说明")
_NON_ACTUAL = re.compile(r"预计|计划|拟于|约定|承诺|预约时间|待上机|待测|待交|待回传|待签核")
_ROW = re.compile(r"^第\s*\d+\s*行\s*\|\s*(.+)$")
_STAGE_TIMES = {
    stage: re.compile(rf"(?:^|[，。、；;\s|])(?:实际)?(?:{labels}){_TIME_LABEL}\s*[:：为]?\s*{_DATE}(?![-/\d:])")
    for stage, labels in _LABELS.items()
}
_WORKSHEET_LABELS = {
    stage: re.compile(rf"(?:实际)?(?:{labels}){_TIME_LABEL}") for stage, labels in _LABELS.items()
}
_DATE_CELL = re.compile(_DATE + r"(?::\d{2}(?:\.\d+)?)?")


@dataclass(frozen=True)
class StageTime:
    batch: str
    stage: str
    value: str
    document_id: str
    line: int


def valid_batch_id(value):
    return isinstance(value, str) and bool(re.fullmatch(_BATCH_ID, value))


def _date(match, cutoff):
    if not match:
        return ""
    try:
        value = dt.date(*(int(match[name]) for name in ("year", "month", "day"))).isoformat()
        if cutoff and value > cutoff:
            return ""
        clock = match["clock"]
        return f"{value} {dt.time.fromisoformat(clock.zfill(5)).strftime('%H:%M')}" if clock else value
    except ValueError:
        return ""


def read_stage_times(document_id, text, matches_scope, *, cutoff=""):
    """Parse an explicitly scoped record row or labelled original line."""
    events = []
    columns = {}
    batch_column = None
    template_sheet = False
    for number, line in enumerate(text.splitlines(), 1):
        line = util.nfkc(line).strip()
        if line.startswith("【工作表:"):
            columns, batch_column = {}, None
            template_sheet = bool(_TEMPLATE.search(line))
        if template_sheet or _TEMPLATE.search(line):
            continue
        if row := _ROW.match(line):
            cells = [cell.strip() for cell in row[1].split("|")]
            if any(_BATCH_HEADER.fullmatch(cell) for cell in cells):
                columns = {i: stage for i, cell in enumerate(cells) for stage, pattern in _WORKSHEET_LABELS.items()
                           if pattern.fullmatch(cell)}
                batch_column = next(i for i, cell in enumerate(cells) if _BATCH_HEADER.fullmatch(cell))
                continue
            if batch_column is None or batch_column >= len(cells) or not matches_scope(row[1]):
                continue
            batch = cells[batch_column]
            if not valid_batch_id(batch):
                continue
            dated = ((stage, _DATE_CELL.fullmatch(cells[i])) for i, stage in columns.items() if i < len(cells))
        else:
            batch_ids = set(_BATCH.findall(line))
            if len(batch_ids) != 1 or not matches_scope(line):
                continue
            batch = batch_ids.pop()
            actual = "；".join(part for part in re.split(r"[，；;,|]", line) if not _NON_ACTUAL.search(part))
            dated = ((stage, match) for stage, pattern in _STAGE_TIMES.items() for match in pattern.finditer(actual))
        events.extend(StageTime(batch, stage, value, document_id, number)
                      for stage, match in dated if (value := _date(match, cutoff)))
    return events


def summarize_stage_times(events):
    """Keep batches separate and retain original locations for contested times."""
    batches = defaultdict(lambda: defaultdict(list))
    for event in events:
        # A short numeric sequence can recur in another document from the same lab.
        scope = event.document_id if re.fullmatch(r"\d{1,4}", event.batch) else ""
        if event not in (entries := batches[(event.batch, scope)][event.stage]):
            entries.append(event)
    if not batches:
        return {}
    (batch, scope), stages = max(batches.items(), key=lambda item: (
        len(item[1]), max(event.value for group in item[1].values() for event in group), item[0]))
    known, conflicts = {}, {}
    for stage in STAGE_LABELS:
        if not (entries := stages.get(stage)):
            continue
        detailed = {event.value for event in entries if len(event.value) > 10}
        days = {event.value[:10] for event in entries}
        if len(days) > 1 or len(detailed) > 1:
            conflicts[stage] = entries
        else:
            known[stage] = max(entries, key=lambda event: len(event.value))
    ordered = list(known.items())
    for index, (later_stage, later) in enumerate(ordered):
        for earlier_stage, earlier in ordered[:index]:
            if (earlier.value[:10] > later.value[:10] or
                    len(earlier.value) == len(later.value) > 10 and earlier.value > later.value):
                conflicts.update({earlier_stage: stages[earlier_stage], later_stage: stages[later_stage]})
    def location(event):
        return {"value": event.value, "document_id": event.document_id, "line": event.line}

    return {"batch": batch, "scope": scope,
            "known": {stage: location(event) for stage, event in known.items() if stage not in conflicts},
            "conflicts": {stage: [location(event) for event in entries] for stage, entries in conflicts.items()}}

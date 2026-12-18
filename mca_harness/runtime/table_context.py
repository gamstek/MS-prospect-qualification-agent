"""Find related annual report passages without constructing quotes or inferring amounts."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Sequence
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .reading_passages import Passage

_TITLE = (
    r"(?:合并|母公司)利润表|主要会计数据(?:和财务指标)?|(?:公司)?研发投入(?:情况)?"
    r"|(?:重要的?)?在建工程项目本[年期]变动情况|在建工程情况|募集资金使用情况对照表"
)
_NUMBERING = r"(?:第[一二三四五六七八九十\d]+[章节]|[（(]?[一二三四五六七八九十\d]+[)）.．、]+)"
_END = r"[ \t|｜]*\r?\n"
_SEP = r"[ \t|｜]+"
_HEADER = re.compile(
    rf"^[ \t]*(?:{_NUMBERING}[ \t]*)?(?P<title>{_TITLE}){_END}"
    rf"(?:[ \t]*20\d\d[ \t]*年[ \t]*1[ \t]*[-–—至][ \t]*12[ \t]*月{_END})?"
    r"[ \t]*单位[ \t]*[:：][ \t]*(?:人民币)?[亿万千]?元"
    rf"(?:[ \t]*币种[ \t]*[:：][ \t]*人民币)?{_END}"
    r"(?P<columns>[ \t|｜]*(?:项目(?:[ \t\r\n]*名称)?|科目|指标|承诺投资项目)"
    rf"(?:{_SEP}附注)?{_SEP}(?:20\d\d[ \t]*年|本期|本年|期末|预算|募集资金)"
    rf"[^。\n]{{0,140}}{_END})",
    re.MULTILINE,
)
_ROW = re.compile(
    r"[ \t|｜]*(?:(?:[一二三四五六七八九十]+、|其中[:：]|(?P<minus>减[ \t]*[:：]))[ \t]*)?"
    r"(?P<label>[\w（）()/、%％-]{2,70})(?: +| *[|｜\t] *)"
    rf"(?:[一二三四五六七八九十]+、\d+{_SEP})?"
    r"(?P<value>[-+]?\d[\d,.]*[%％]?|[-—]+)"
    r"(?:[ \t|｜]+[\d.,%％+—\-/]+)*(?:[ \t|｜]+(?:自筹|募集资金|银行贷款))?"
    r"[ \t|｜]*(?:\r?\n|\Z)"
)
_CONTINUED = re.compile(rf"[ \t]*(?P<title>{_TITLE})[ \t]*[（(]续表?[）)]{_END}")
_METRIC = re.compile(
    r"营业总?收入|营业成本|税金及附加|销售费用|管理费用|研发(?:费用|投入)|利润总额|净利润|归属于.*净利润"
)
_RD_SHARE = re.compile(r"研发投入(?:总额|金额)?(?:占营业收入的?)?(?:比例|占比|比重)")
_STOP = re.compile(
    r"(?:小计|合计|总计|项目|项目名称|科目)$|(?:附?表|Table)\d|第[一二三四五六七八九十\d]+[章节]",
    re.IGNORECASE,
)


def _specificity(label: str, title: str, columns: str, question: str) -> int:
    """Prefer an explicitly scoped line item over a generic metric or alias."""
    if "工程" in title or "募集资金" in title:
        # A generic budget request or a partial project name cannot identify a row.
        named = (
            len(label) >= 4
            and label in question
            and ("预算" not in question or "预算" in columns)
            and re.search(
                rf"(?:^|[\s：:、，。‘“「]|核对|核实|查询|查找){re.escape(label)}"
                r"(?=$|[\s：:、，。’”」的]|预算|金额|期末|进度)",
                question,
            )
        )
        return 3 if named else 0
    metric = re.sub(r"[（(](?:[亿万千]?元|[%％])[）)]$", "", label)
    exact = metric in question and _METRIC.fullmatch(metric)
    if exact and not (metric == "研发投入" and _RD_SHARE.search(question)):
        target = rf"(?:利润表)?的?[ \t]*{re.escape(metric)}"
        parent_hit = re.search(r"(?:母公司|单体)" + target, question)
        group_hit = re.search(r"(?:合并|集团)" + target, question)
        if parent_hit or group_hit:
            if (parent_hit and title == "母公司利润表") or (group_hit and title == "合并利润表"):
                return 3
            return 0
    parent = "母公司" in question or "单体" in question
    group = "合并" in question or "集团" in question
    if parent != group and not title.startswith("母公司" if parent else "合并"):
        return 0
    if _RD_SHARE.search(question):
        if _RD_SHARE.fullmatch(metric):
            return 2
        # The Q09 reading prompt can request both a share and expense information.
        # Keep an expense row as context only for that separate request.
        return int(metric == "研发费用" and "研发费用" in question)
    if exact:
        return 2
    if metric in {"研发投入金额", "研发投入总额"}:
        return int("研发投入" in question)
    return int(metric == "营业收入" and "营收" in question)


def table_passages(
    ranked: Sequence[Passage], text: str, question: str, prior: Sequence[Passage]
) -> tuple[Passage, ...]:
    """Locate one complete header and a requested row in an uninterrupted table.

    Args:
        ranked: Eligible passages from one original, ordered by question relevance.
        text: Original text with unchanged PDF page offsets.
        question: Active reading question.
        prior: Previously selected passages to prefer when resolving ties.

    Returns:
        Existing source spans only. An unmarked page break, missing cell, intervening
        caption or non-table line cannot supply context for a later row.
    """
    if not re.search(r"收入|营收|利润|研发|成本|税金|费用|预算|工程|项目|募集资金|期末", question):
        return ()
    spans = sorted(ranked, key=lambda span: span.start)
    starts = [span.start for span in spans]
    order = {span: index for index, span in enumerate(ranked)}
    preferred = set(prior)
    best: tuple[Passage, ...] = ()
    priority = (0, True, len(ranked))

    def covering(start: int, end: int) -> list[Passage]:
        first = bisect_right(starts, start) - 1
        last = bisect_right(starts, end - 1) - 1
        if first < 0 or spans[last].end < end:
            return []
        parts = spans[first : last + 1]
        if any(a.end != b.start or a.page != b.page for a, b in pairwise(parts)):
            return []
        return parts

    for header in _HEADER.finditer(text):
        parts = covering(header.start(), header.end() - 1)
        if not parts:
            continue
        page = parts[0].page
        cursor = header.end()
        while cursor < len(text):
            if marker := _CONTINUED.match(text, cursor):
                end = marker.end()
                if text.startswith(header["columns"], end):
                    end += len(header["columns"])
                continuation = covering(cursor, end - 1)
                if (
                    not page
                    or page != parts[0].page
                    or not continuation
                    or continuation[0].page != page + 1
                    or continuation[0].start != cursor
                    or marker["title"] != header["title"]
                ):
                    break
                page += 1
                cursor = end
                parts.extend(continuation)
            row = _ROW.match(text, cursor)
            if not row or _STOP.match(row["label"]):
                break
            if row["minus"] and not header["title"].endswith("利润表"):
                break
            cursor = row.end()
            body = covering(row.start(), row.start() + len(row[0].rstrip()))
            if not body or body[0].page != page:
                break
            if len(body) != 1 or not re.search(r"\d", row["value"]):
                continue
            match = _specificity(row["label"], header["title"], header["columns"], question)
            if not match:
                continue
            score = (-match, body[0] not in preferred, order[body[0]])
            if score < priority:
                priority = score
                best = tuple(dict.fromkeys([*parts, *body]))
    return best
